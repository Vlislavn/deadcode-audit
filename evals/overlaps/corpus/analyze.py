"""Reproduce the calibration numbers from pairs.jsonl alone (no source repo needed).
python3 analyze.py   ->  precision of rules on the labelled pairs, with Wilson 95% CI."""
import json, ast, re, math
def wilson(k, n, z=1.96):
    if not n: return (0.0, 0.0)
    p = k/n; d = 1+z*z/n; c = p+z*z/(2*n); a = z*math.sqrt(p*(1-p)/n+z*z/(4*n*n)); return ((c-a)/d, (c+a)/d)
recs = [json.loads(l) for l in open('pairs.jsonl')]
recs = [r for r in recs if r['final'] in ('TP', 'FP')]
def pure(text):  # no SQL / HTTP / argparse / await / self-state
    try: text = ast.unparse(ast.parse(text.strip() if text.startswith('def') or text.startswith('async') or text.startswith('@') else text))
    except SyntaxError: pass
    return not re.search(r'\.execute\(|sqlite3|requests|httpx|argparse|add_argument|await |self\.', text)
def p1(r): 
    v = r['scores']['pass1_combined']; return float(v) if v != '' else None
def row(name, sub):
    tp = sum(r['final'] == 'TP' for r in sub); lo, hi = wilson(tp, len(sub))
    print(f"{name:58} {tp:3}/{len(sub):3} = {tp/max(1,len(sub)):.2f}  95% CI [{lo:.2f},{hi:.2f}]")
py = [r for r in recs if r['lang'] == 'py']
band = [r for r in py if p1(r) is not None and p1(r) >= 0.8]
isp = lambda r: pure(r['left_src']['text']) and pure(r['right_src']['text'])
row('stratified sample, all (8% real by design of strata)', [r for r in recs if r['set'] == 'stratified_sample'])
row('py, pass1 combined>=0.8 (sample part + blind hold-out)', band)
row('  ... hold-out only', [r for r in band if r['set'].startswith('blind')])
row('  ... and "pure" (rule under test)', [r for r in band if isp(r)])
row('  ... hold-out only and pure', [r for r in band if isp(r) and r['set'].startswith('blind')])
row('  ... not pure', [r for r in band if not isp(r)])
row('js, pass1 (sample)', [r for r in recs if r['lang'] == 'js' and p1(r) is not None])
row('found only by pass 2 (embeddings)', [r for r in recs if p1(r) is None])
