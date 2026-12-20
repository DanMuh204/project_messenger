from unittest.mock import Mock, patch
import pytest
import messenger
import components
import lifecycle
import install


def test_cli():
    assert messenger.parse(["disable", "chat", "--instance", "2"]).instance == 2
    assert messenger.parse(["enable", "--all"]).all
    for args in [
        ["fail", "chat"],
        ["enable"],
        ["enable", "redis", "--all"],
        ["disable", "pg-chat", "--role", "primary", "--instance", "1"],
    ]:
        with pytest.raises(SystemExit):
            messenger.parse(args)


@pytest.mark.parametrize(
    "name,index", [("chat", 0), ("chat", 3), ("rabbitmq", 4), ("auth", 1)]
)
def test_wrong_index(name, index):
    c = Mock()
    with pytest.raises(RuntimeError):
        components.target(c, name, index)
    assert not c.mock_calls


def test_pg_identity():
    c = Mock()
    c.get.side_effect = [
        {"metadata": {}, "status": {"currentPrimary": "pg-chat-2"}},
        {
            "items": [
                {"metadata": {"name": "pg-chat-1"}},
                {"metadata": {"name": "pg-chat-2"}},
            ]
        },
    ]
    with patch("components.ready", return_value=True):
        assert components.target(c, "pg-chat", role="primary")["pod"] == "pg-chat-2"


def test_saved_selection(tmp_path):
    m = lifecycle.Manager(tmp_path)
    item = dict(name="chat", instance=1, role=None, count=2, pod="chat-01")
    with (
        patch("lifecycle.target", return_value=item),
        patch("lifecycle.change") as call,
    ):
        m.disable("chat", 1)
        m = lifecycle.Manager(tmp_path)
        with pytest.raises(RuntimeError):
            m.enable("chat", 2)
        m.enable("chat", 1)
        call.assert_called_with(m.c, item, True)
        assert not lifecycle.Manager(tmp_path).off


def test_failed_operation_is_recoverable(tmp_path):
    m = lifecycle.Manager(tmp_path)
    with (
        patch(
            "lifecycle.target",
            return_value=dict(name="redis", instance=None, role=None),
        ),
        patch("lifecycle.change", side_effect=RuntimeError),
    ):
        with pytest.raises(RuntimeError):
            m.disable("redis")
    assert lifecycle.Manager(tmp_path).off["redis"]["pending"]


def test_migration_routing():
    c = Mock()
    with patch("install.primary", side_effect=lambda c, d: "pg-" + d):
        install.migrate(c)
    ledger = [
        v.args for v in c.sql.call_args_list if "pg_advisory_xact_lock" in v.args[0]
    ]
    assert len(ledger) == 6
    for sql, db, pod in ledger:
        assert "checksum" in sql and db == pod[3:] + "_db"
        assert ("SET ROLE auth_app;" in sql) == (db == "auth_db")


def test_direct_install():
    c = Mock()
    c.get.side_effect = [
        {"spec": {"clusterIP": "10.0.0.1"}},
        {"items": [{"endpoints": [{"addresses": ["10.0.0.2"]}]}]},
    ]
    with (
        patch("install.sp.check_output", return_value="abc"),
        patch("install.sp.check_call"),
        patch("install.until", side_effect=lambda fn, *a: fn()),
        patch("install.prepare_secrets"),
        patch("install.configs", return_value="abc"),
        patch("install.database"),
        patch("install.migrate"),
        patch("install.bootstrap"),
        patch("install.split_cron"),
        patch("install.rollout"),
        patch("install.ready", return_value=True),
    ):
        c.get.side_effect = list(c.get.side_effect) + [{"status": {"readyReplicas": 3}}]
        install.provision(c)
    objects = [
        o
        for a in c.apply.call_args_list
        if isinstance(a.args[0], list)
        for o in a.args[0]
    ]
    assert {o["metadata"]["name"] for o in objects if o["kind"] == "Cluster"} == {
        "pg-auth",
        "pg-chat",
    }
    assert not any("pg6-rw" in str(o) for o in objects)
