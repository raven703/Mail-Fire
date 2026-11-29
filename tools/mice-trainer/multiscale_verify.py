"""Independent verification and comparisons for a completed context run."""
import argparse
import hashlib
import json
from pathlib import Path

from multiscale_context import MODELS, decide, metric, read, rows, sha, write


def verify(output, previous):
    assert (output/'COMPLETE').exists(), 'Inference must finish first'
    lock = read(output/'detection-config.json')
    assert sha(output/'detection-config.json') == read(output/'FROZEN.json')['sha256']
    summary = read(output/'summary.json')
    records = rows(output/'predictions-all.jsonl')
    checks = []
    for mid, cfg in lock['models'].items():
        for role in ['development', 'diagnostic']:
            rr = [r for r in records if r['model']==mid and r['role']==role]
            assert len(rr) == (500 if role=='development' else 100)
            for key, config in cfg['configurations'].items():
                pred = [decide(r,config) for r in rr]
                assert pred == [r['decisions'][key] for r in rr]
                m = metric([cfg['category'] in r['labels'] for r in rr],pred)
                assert all(summary['models'][mid][role][key][k] == v for k,v in m.items())
                checks.append((mid,role,key))
    previous_lock=read(previous/'detection-config.json')
    comparisons={}
    for role, name in [('development','development-scores.jsonl'),('diagnostic','diagnostic-scores.jsonl')]:
        old=rows(previous/name)
        comparisons[role]={}
        for mid,(engine,cat) in MODELS.items():
            rr=[r for r in records if r['model']==mid and r['role']==role]
            by={r['id']:r for r in old}
            assert len(by)==len(rr) and set(by)=={r['id'] for r in rr}
            aligned=[by[r['id']] for r in rr]
            def old_decide(r,c):
                value=r[c['score_field']][c['leader']['feature']]
                return value>=c['leader']['upper'] or (value>=c['leader']['lower'] and c['supporter'] is not None and
                    r[c['score_field']][c['supporter']['feature']]>=c['supporter']['threshold'])
            oldcfg=previous_lock['categories'][cat]
            oldpred=[old_decide(r,oldcfg) for r in aligned]
            oldfeatures=previous_lock['standalone'][cat]
            family='SetFit' if engine=='setfit' else 'RuBERT'
            eligible=[(k,c) for k,c in oldfeatures.items() if k.split('.')[0]==family]
            # Winner based only on old B500 calibration, identical for both roles.
            cal=read(previous/'standalone-calibration.json')[cat]
            feature,ocfg=max(eligible,key=lambda pair:(cal[pair[0]]['metrics']['f1'],cal[pair[0]]['metrics']['precision']))
            previous_neural=[old_decide(r,ocfg) for r in aligned]
            key=lock['models'][mid]['selected_keys']['overall']
            new=[r['decisions'][key] for r in rr]
            truth=[cat in r['labels'] for r in rr]
            cmp={'new_selected_key':key,'new':metric(truth,new),
                 'previous_priority':metric(truth,oldpred),'previous_neural_feature':feature,
                 'previous_neural':metric(truth,previous_neural)}
            for label,base in [('priority',oldpred),('neural',previous_neural)]:
                cmp['vs_previous_'+label]={
                    'additional_TP_ids':[r['id'] for r,t,b,v in zip(rr,truth,base,new) if t and v and not b],
                    'new_FP_ids':[r['id'] for r,t,b,v in zip(rr,truth,base,new) if not t and v and not b],
                    'lost_TP_ids':[r['id'] for r,t,b,v in zip(rr,truth,base,new) if t and b and not v],
                    'removed_FP_ids':[r['id'] for r,t,b,v in zip(rr,truth,base,new) if not t and b and not v]}
            comparisons[role][mid]=cmp
    write(output/'previous-best-comparison.json',comparisons)
    # Count unique mail lengths once per corpus, not four times per model.
    lengths={}
    for role in ['development','diagnostic']:
        rr=[r for r in records if r['model']=='model-2' and r['role']==role]
        lengths[role]={'n':len(rr),'body_gt512':sum(r['body_tokens']>512 for r in rr),
            'body_gt1024':sum(r['body_tokens']>1024 for r in rr),
            'subject_body_gt512':sum(r['body_tokens']+r['subject_tokens']+2>512 for r in rr),
            'subject_body_gt1024':sum(r['body_tokens']+r['subject_tokens']+2>1024 for r in rr),
            'max_body_tokens':max(r['body_tokens'] for r in rr)}
    write(output/'length-coverage.json',lengths)
    inventory=[]
    for root in [Path.home()/'Mice/Trainer',Path.home()/'mice-trainer-data/datasets',Path.home()/'Mice/test-data']:
        if root.exists():
            inventory.extend(str(p) for p in root.rglob('*') if '1000' in p.name.lower() or 'holdout' in p.name.lower())
    write(output/'fresh-corpus-inventory.json',{'searched_roots':['~/Mice/Trainer','~/mice-trainer-data/datasets','~/Mice/test-data'],
        'candidates':inventory,'fresh_independently_authored_B1000_B_found':False,
        'limitation':'No claim about external/unmounted sources; A-100 diagnostic only'})
    detail=['\n## Итоговый сравнительный анализ\n',
        '### Фактическая представленность длинных писем\n',
        '```json\n'+json.dumps(lengths,ensure_ascii=False,indent=2)+'\n```\n',
        'Число body-токенов и длина subject+body со specials показаны отдельно. '
        'Страты >512 и >1024 не следует складывать: они вложенные. '
        'Вывод о длинном контексте ограничен доступными длинными письмами и отсутствием свежего слепого теста.\n',
        '| Model | Role | Winner | P/R/F1 | Previous priority P/R/F1 | Previous neural P/R/F1 |\n',
        '|---|---|---|---|---|---|\n']
    for role, models in comparisons.items():
        for mid,c in models.items():
            detail.append(f"| {mid} | {role} | {c['new_selected_key']} | "+' | '.join('/'.join(f'{100*c[name][k]:.2f}'
                for k in ['precision','recall','f1']) for name in ['new','previous_priority','previous_neural'])+' |\n')
    detail+=['\n### Есть ли преимущество у нескольких масштабов?\n']
    for mid,cfg in lock['models'].items():
        ss=summary['models'][mid]
        single,multi=cfg['selected_keys']['single'],cfg['selected_keys']['multiscale']
        a,b=ss['development'][single],ss['development'][multi]
        da,db=ss['diagnostic'][single],ss['diagnostic'][multi]
        detail.append(f"- {mid}: single `{single}`, multiscale `{multi}`. B500 F1 {a['f1']*100:.2f}% → {b['f1']*100:.2f}%; "
            f"diagnostic F1 {da['f1']*100:.2f}% → {db['f1']*100:.2f}%. "
            f"B500 цель P/R/F1≥95% у overall: {all(ss['development'][cfg['selected_keys']['overall']][k]>=.95 for k in ['precision','recall','f1'])}. "
            'Диагностика не использовалась для смены победителя.\n')
    detail+=['\n### Лучший фиксированный размер (абзацный контроль исключён)\n',
        'Выбор ниже сделан по development F1/Precision/Recall среди всех whole/windows и theme вариантов. '
        'Существующий single включает paragraph-контроль и потому не всегда имеет фиксированный размер.\n']
    fixed={}
    for mid,cfg in lock['models'].items():
        ms=summary['models'][mid]
        candidates=[k for k in cfg['configurations'] if k.split('.')[0].isdigit()]
        key=max(candidates,key=lambda k:tuple(ms['development'][k][v] for v in ['f1','precision','recall']))
        fixed[mid]={'feature':key,'configuration':cfg['configurations'][key],
                    'development':ms['development'][key],'diagnostic':ms['diagnostic'][key]}
        detail.append(f"- {mid}: `{key}`; B500 P/R/F1="+
            '/'.join(f'{100*ms["development"][key][v]:.2f}%' for v in ['precision','recall','f1'])+
            '; diagnostic P/R/F1='+
            '/'.join(f'{100*ms["diagnostic"][key][v]:.2f}%' for v in ['precision','recall','f1'])+'.\n')
    write(output/'best-fixed-context.json',fixed)
    detail+=['\n### Контекст обучения и границы вывода\n',
        'SetFit: по сохранённому base sentence_bert_config, отсутствию max_length override в обучающем коде, '
        'аргументам установленной библиотеки и сохранённому tokenizer.model_max_length восстановлен потолок 2048. '
        'RuBERT: обучающий BinaryData жёстко ограничен 512. Это не новая тренировка и не историческая трасса tensor lengths. '
        'На размерах >512 у RuBERT меняется режим применения прежних весов: архитектурная допустимость сама по себе '
        'не гарантирует качество. Native SetFit реально проверен hook-пробой; init_kwargs.max_length=512 нельзя '
        'считать фактическим потолком без такой проверки.\n',
        '\n### Полные дополнительные срабатывания\n',
        'Для КАЖДОЙ конфигурации новые TP/FP и потери сохранены в summary.json относительно '
        '512.subject.whole. Для выбранных overall относительно предыдущих лучших конфигураций — '
        'previous-best-comparison.json. Это позволяет не скрывать регрессии за ростом Recall.\n']
    report=(output/'REPORT.md').read_text()
    marker='\n## Итоговый сравнительный анализ\n'
    report=report.split(marker)[0]+''.join(detail)
    (output/'REPORT.md').write_text(report)
    errors=rows(output/'errors.jsonl')
    # Independently verify error cardinality for every configuration.
    from collections import Counter
    counts=Counter((e['model'],e['role'],e['configuration']) for e in errors)
    for mid,role,key in checks:
        m=summary['models'][mid][role][key]
        assert counts[(mid,role,key)]==m['FP']+m['FN']
    (output/'multiscale_verify.py').write_bytes(Path(__file__).read_bytes())
    write(output/'independent-verification.json',{'configurations_checked':len(checks),
        'prediction_rows':len(records),'error_rows':len(errors),'decision_and_metrics_checks':'PASS',
        'config_hash_unchanged':True})
    write(output/'SHA256SUMS.json',{str(f.relative_to(output)):sha(f) for f in output.rglob('*')
        if f.is_file() and f.name!='SHA256SUMS.json'})
    for name,digest in read(output/'SHA256SUMS.json').items():
        assert hashlib.sha256((output/name).read_bytes()).hexdigest()==digest
    print('VERIFIED',len(checks),'configurations',len(records),'prediction rows')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--previous',type=Path,default=Path.home()/'mice-trainer-data/research/priority-two-threshold/run-20261129T070152835635Z')
    args=parser.parse_args()
    verify(args.output,args.previous)


if __name__=='__main__':
    main()