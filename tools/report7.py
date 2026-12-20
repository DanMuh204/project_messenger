"""Generate a Russian Markdown comparison and SVG, without third-party plotting libraries."""
import json
from pathlib import Path
from statistics import median
import sys


def report(rows, path):
    groups={}
    for row in rows:
        groups.setdefault((row['mode'],row['rate'],row['n']),[]).append(row)
    fault,=groups.pop(('failover',20,2))
    summary={}
    out=['# Сравнение конфигураций Chat','',
         'Для каждой строки взяты медианы трёх прогонов. Ошибки и пропуски суммированы. '
         'CPU и память относятся к сумме подов Chat. RAM измерена в конце прогона.','',
         '| Сценарий | Цель, RPS | Реплики | Успешных/с | Среднее, мс | p50 | p95 | p99 | Ошибки / запросы | Пропуски | CPU, m | RAM, МиБ |',
         '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    for key,group in sorted(groups.items()):
        if len(group)!=3:
            raise ValueError('Need three runs per point')
        good=median(r['ok']/r['seconds'] for r in group)
        tm=[median(r['ms'][k] for r in group) for k in ['avg','med','p(95)','p(99)']]
        summary[key]=(good,tm[2])
        bad=sum(r['bad'] for r in group)
        total=sum(r['bad']+r['ok'] for r in group)
        drop=sum(r['drop'] for r in group)
        cpu,ram=[median(r[k] for r in group) for k in ('cpu_m','ram_mib')]
        values=[*key,round(good,2),*[round(x,2) for x in tm],f'{bad}/{total}',drop,cpu,ram]
        out.append('| '+' | '.join(map(str,values))+' |')
    out+=['','## Эффект при одинаковой заданной нагрузке','',
          'S = RPS₂ / RPS₁. E = S / 2. При ограниченном генератором потоке коэффициенты '
          'описывают фактически обработанный поток. Предел пропускной способности этим тестом не устанавливается.','',
          '| Сценарий | RPS | S | E | Снижение p95 | Доля IP A / B |',
          '|---|---:|---:|---:|---:|---:|']
    for (m,r,n), (speed,t) in sorted(summary.items()):
        if n!=2:
            continue
        base,bt=summary[m,r,1]
        a,b=[sum(x[k] for x in groups[m,r,n]) for k in ('a','b')]
        out.append(f'| {m} | {r} | {speed/base:.3f} | {speed/base/2:.1%} | {1-t/bt:.1%} | {a/(a+b):.1%} / {b/(a+b):.1%} |')
    out+=['','![Задержка и успешные запросы](comparison.svg)','',
          '## Замена пода','',
          f"От команды удаления до ответов от обоих готовых подов прошло {fault['recovery_s']} с. "
          f"За весь прогон получено {fault['ok']} корректных ответов, ошибок {fault['bad']}, "
          f"пропущено итераций {fault['drop']}. Время замены не равно времени недоступности сервиса."]
    path.mkdir(exist_ok=True,parents=True)
    (path/'results.md').write_text('\n'.join(out)+'\n')
    svg=['<svg xmlns="http://www.w3.org/2000/svg" width="800" height="360" font-family="sans-serif" font-size="14">',
         '<rect width="100%" height="100%" fill="white"/>',
         '<text x="35" y="30" font-size="18">Смешанная нагрузка · медианы трёх прогонов</text>',
         '<text x="530" y="30" fill="#2457ac">1 реплика</text><text x="640" y="30" fill="#ae4609">2 реплики</text>']
    for col,title in enumerate(['Успешные запросы/с','Задержка p95, мс']):
        x=42+390*col
        svg.append(f'<text x="{x}" y="70">{title}</text>')
        peak=max(v[col] for k,v in summary.items() if k[0]=='mixed')
        for i,r in enumerate((10,25,50,100)):
            y=108+i*60
            svg.append(f'<text x="{x}" y="{y+10}">{r}</text>')
            for n,color in enumerate(('#2457ac','#ae4609'),1):
                value=summary['mixed',r,n][col]
                w=230*value/peak
                pos=y+(n-1)*19
                svg.append(f'<rect x="{x+40}" y="{pos-12}" width="{w}" height="14" fill="{color}"/>'
                           f'<text x="{x+46+w}" y="{pos}">{value:.2f}</text>')
        svg.append(f'<text x="{x}" y="345">Слева указана цель, запросов/с</text>')
    (path/'comparison.svg').write_text('\n'.join(svg+['</svg>']))


if __name__=='__main__':
    source=Path(sys.argv[1])
    report([json.loads(line) for line in source.read_text().splitlines()],source.parent)
