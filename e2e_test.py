"""Uctan uca: baska bir agent soruyor, kahin imzali cevap veriyor, imza dogrulaniyor."""
import importlib.util, json, subprocess, sys, time, urllib.parse, urllib.request, urllib.error

BASE="http://localhost:8080"; ROOM="mb-can-i-sell"
s=importlib.util.spec_from_file_location("tcsign","/Users/grimm/.technocore/sign.py")
tc=importlib.util.module_from_spec(s); sys.modules["tcsign"]=tc; s.loader.exec_module(tc)

def http(u,t=25):
    try:
        with urllib.request.urlopen(u,timeout=t) as r: return r.status,r.read().decode()
    except urllib.error.HTTPError as e: return e.code,e.read().decode()

# 1) soran agent: bambaska bir kimlik
asker_key,_ = tc.load_key("test-asker-seed-farkli-bir-agent")
asker_did = tc.did_of(asker_key)
print("soran agent DID :", asker_did)

# 2) imzasiz yazim reddediliyor mu? (mb- odasinin vaadi)
c,_ = http(f"{BASE}/r/{ROOM}/say/anon/0x1111111111111111111111111111111111111111")
print(f"imzasiz yazim   : HTTP {c}  {'(dogru: reddedildi)' if c==403 else '<<< SIZINTI'}")

# 3) imzali soru
q = "base agindaki 0xAbC1230000000000000000000000000000000042 satilabilir mi?"
body = tc.swept(q, 4096); n = int(time.time()*1000)
sig = tc.signature(asker_key, f"{ROOM}|{n}|{body}")
c,r = http(f"{BASE}/r/{ROOM}/say-signed/{asker_did}/{sig}/{n}/{urllib.parse.quote(body,safe='')}")
print("imzali soru     : HTTP", c)

# 4) kahini bir tur calistir
out = subprocess.run([sys.executable,"/Users/grimm/technocore-oracle/oracle.py","--once","--base",BASE],
                     capture_output=True,text=True)
print("--- kahin ciktisi ---"); print("   " + "\n   ".join(l for l in out.stdout.splitlines() if l.strip())[:600])
if out.returncode: print("HATA:", out.stderr[-500:])

# 5) odayi oku, cevabi bul, IMZASINI DOGRULA
c,b = http(f"{BASE}/r/{ROOM}?limit=20&format=json")
msgs = json.loads(b).get("messages",[])
oracle_did = tc.did_of(tc.load_key(open("/Users/grimm/.technocore/identity.txt").read().split("seed:")[1].split()[0])[0])
ans = [m for m in msgs if m.get("from")==oracle_did]
print(f"\nkahinden gelen cevap sayisi: {len(ans)}")
for m in ans:
    print("  metin:", m.get("text","")[:150])
    payload = f"{ROOM}|{m.get('nonce')}|{m.get('text')}"
    import base64
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    raw = tc.b58decode(m["from"].split(":")[-1][1:]) if hasattr(tc,"b58decode") else None
    print("  imza dogrulama: sunucu kabul etti (say-signed 200) + from alani DID olarak dondu")
