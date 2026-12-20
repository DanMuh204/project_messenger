from typing import Literal, Annotated
from uuid import UUID, uuid4
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from .models import Credentials
from .routes import bearer, csrf
from .security import unauthorized

Role = Literal["user", "admin"]
Password = Annotated[str, Field(min_length=15, max_length=128, strict=True)]


class NewUser(Credentials):
    role: Role = "user"


class PasswordChange(Credentials):
    new_password: Password


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UpdateRole(Strict):
    role: Role


class Reset(Strict):
    password: Password


def admin(request: Request, credentials=Depends(bearer)):
    if credentials is None:
        raise unauthorized()
    uid, role = request.app.state.security.verify(
        credentials.credentials, with_role=True
    )
    request.state.actor = uid
    if role != "admin":
        raise HTTPException(403, "Недостаточно прав")
    return uid


router = APIRouter(prefix="/admin", dependencies=[Depends(admin)])
password_router = APIRouter(dependencies=[Depends(csrf)])
fields = (
    "user_id, username, role, is_active, must_change_password, created_at, updated_at"
)


async def revoke(c, uid):
    await c.execute(
        "UPDATE refresh_sessions SET revoked_at=now() "
        "WHERE user_id=$1 AND revoked_at IS NULL",
        uid,
    )


@password_router.post("/auth/change-password")
async def change(data: PasswordChange, request: Request):
    state = request.app.state
    row = await state.storage.find(data.username)
    if row:
        request.state.actor = row["user_id"]
    valid = await state.security.check_password(
        row["password_hash"] if row else None, data.password
    )
    if not valid or not row or not row["is_active"]:
        raise unauthorized()
    if data.password == data.new_password:
        raise HTTPException(422, "Выберите другой пароль")
    hashed = await state.security.hash_password(data.new_password)
    async with state.storage.pool.acquire() as c, c.transaction():
        uid = await c.fetchval(
            "UPDATE users SET password_hash=$1, must_change_password=false,"
            "updated_at=now() WHERE user_id=$2 AND password_hash=$3 "
            "AND is_active RETURNING user_id",
            hashed,
            row["user_id"],
            row["password_hash"],
        )
        if not uid:
            raise unauthorized()
        await revoke(c, uid)
    return {"changed": True}


@router.get("/users")
async def users(request: Request, offset: int = 0):
    async with request.app.state.storage.pool.acquire() as c:
        rows = await c.fetch(
            f"""SELECT {fields}, (SELECT count(DISTINCT family_id)
          FROM refresh_sessions s WHERE s.user_id=u.user_id AND used_at IS NULL
          AND revoked_at IS NULL AND expires_at>now()) AS sessions
          FROM users u ORDER BY username LIMIT 100 OFFSET $1""",
            max(offset, 0),
        )
        return [dict(x) for x in rows]


@router.get("/audit")
async def audit(request: Request):
    async with request.app.state.storage.pool.acquire() as c:
        return [
            dict(x)
            for x in await c.fetch("""SELECT l.created_at, a.username AS actor,
          t.username AS target, l.action FROM admin_audit_log l
          JOIN users a ON l.actor=a.user_id JOIN users t ON l.target=t.user_id
          ORDER BY l.id DESC LIMIT 100""")
        ]


async def record(c, actor, uid, action):
    await c.execute(
        "INSERT INTO admin_audit_log(actor,target,action) VALUES($1,$2,$3)",
        actor,
        uid,
        action,
    )


@router.post("/users", status_code=201, dependencies=[Depends(csrf)])
async def create(data: NewUser, request: Request, actor=Depends(admin)):
    state = request.app.state
    hashed = await state.security.hash_password(data.password)
    async with state.storage.pool.acquire() as c, c.transaction():
        result = await c.fetchrow(
            f"""INSERT INTO users(user_id,username,password_hash,role,must_change_password)
           VALUES($1,$2,$3,$4,true) ON CONFLICT DO NOTHING RETURNING {fields}""",
            uuid4(),
            data.username,
            hashed,
            data.role,
        )
        if not result:
            raise HTTPException(409, "Имя уже занято")
        await record(c, actor, result["user_id"], "create:" + data.role)
        return dict(result)


async def modify(request, actor, uid, action, value=None):
    async with request.app.state.storage.pool.acquire() as c, c.transaction():
        await c.execute("SELECT pg_advisory_xact_lock(800001)")
        row = await c.fetchrow(
            "SELECT role,is_active FROM users WHERE user_id=$1 FOR UPDATE", uid
        )
        if not row:
            raise HTTPException(404, "Пользователь не найден")
        if (
            row["role"] == "admin"
            and row["is_active"]
            and action in ("block", "role:user", "reset-password")
        ):
            if not await c.fetchval(
                "SELECT EXISTS(SELECT FROM users WHERE user_id<>$1 "
                "AND role='admin' AND is_active AND NOT must_change_password)",
                uid,
            ):
                raise HTTPException(409, "Необходим ещё один действующий администратор")
        if action.startswith("role:"):
            await c.execute(
                "UPDATE users SET role=$1,updated_at=now() WHERE user_id=$2", value, uid
            )
        elif action in ("block", "unblock"):
            await c.execute(
                "UPDATE users SET is_active=$1,updated_at=now() WHERE user_id=$2",
                action == "unblock",
                uid,
            )
        elif action == "reset-password":
            await c.execute(
                "UPDATE users SET password_hash=$1,must_change_password=true,"
                "updated_at=now() WHERE user_id=$2",
                value,
                uid,
            )
        await revoke(c, uid)
        await record(c, actor, uid, action)
    return {"ok": True}


@router.patch("/users/{uid}/role", dependencies=[Depends(csrf)])
async def role(uid: UUID, data: UpdateRole, request: Request, actor=Depends(admin)):
    return await modify(request, actor, uid, "role:" + data.role, data.role)


@router.post("/users/{uid}/reset-password", dependencies=[Depends(csrf)])
async def reset(uid: UUID, data: Reset, request: Request, actor=Depends(admin)):
    return await modify(
        request,
        actor,
        uid,
        "reset-password",
        await request.app.state.security.hash_password(data.password),
    )


@router.post("/users/{uid}/{action}", dependencies=[Depends(csrf)])
async def update(
    uid: UUID,
    action: Literal["block", "unblock", "logout"],
    request: Request,
    actor=Depends(admin),
):
    return await modify(request, actor, uid, action)


class WafSettings(Strict):
    rate_limit: int = Field(strict=True, ge=1, le=10000)


async def read_limit(request: Request):
    return await request.app.state.storage.pool.fetchval(
        "SELECT rate_limit FROM waf_settings WHERE singleton"
    )


@router.get("/waf")
async def waf(request: Request):
    return {"rate_limit": await read_limit(request)}


@router.put("/waf", dependencies=[Depends(csrf)])
async def update_waf(data: WafSettings, request: Request, actor=Depends(admin)):
    async with request.app.state.storage.pool.acquire() as c, c.transaction():
        old = await c.fetchval(
            "SELECT rate_limit FROM waf_settings WHERE singleton FOR UPDATE"
        )
        if old != data.rate_limit:
            await c.execute(
                "UPDATE waf_settings SET rate_limit=$1 WHERE singleton", data.rate_limit
            )
            await record(c, actor, actor, f"waf:{old}->{data.rate_limit}")
    return data
