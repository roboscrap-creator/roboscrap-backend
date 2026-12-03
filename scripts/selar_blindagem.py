#!/usr/bin/env python3
import os, re, sys, json, hmac, hashlib
from pathlib import Path
from datetime import datetime

REPO = Path(__file__).resolve().parent.parent
MP = REPO / "scripts" / "blindagem_irrevogavel.json"
VP = REPO / "scripts" / "verificar_blindagem.py"
KF = Path.home() / ".cinemax_blindagem.key"

chave = os.getenv("BLINDAGEM_MASTER_KEY", "").strip() or (KF.read_text(encoding="utf-8").strip() if KF.exists() else "")
if not chave:
    print("ERRO: Chave Mestra ausente em ~/.cinemax_blindagem.key")
    sys.exit(1)

def sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()

def canonical_payload(d: dict) -> bytes:
    c = {k: v for k, v in d.items() if k != "assinatura_hmac"}
    return json.dumps(c, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

padrao_tag = re.compile(r"\[BLINDADO[^\]\r\n]{0,90}\]")
exts = {".dart", ".py", ".yml", ".yaml", ".kt"}
ign = {".git", "build", ".dart_tool", "__pycache__", ".venv", "venv"}
novos, vistos = [], set()
for root, dirs, files in os.walk(REPO):
    dirs[:] = [d for d in dirs if d not in ign]
    for fn in sorted(files):
        p = Path(root) / fn
        if p.suffix not in exts:
            continue
        rel = p.relative_to(REPO).as_posix()
        if rel.startswith("scripts/"):
            continue
        for tag in sorted(set(padrao_tag.findall(p.read_text(encoding="utf-8", errors="replace")))):
            if (rel, tag) not in vistos:
                vistos.add((rel, tag))
                novos.append({"arquivo": rel, "padrao": tag})

atual = json.loads(MP.read_text(encoding="utf-8")) if MP.exists() else {}
antigos = atual.get("obrigatorios", [])
forcar = "--forcar-remocao" in sys.argv
rem = sorted({(x["arquivo"], x["padrao"]) for x in antigos} - {(x["arquivo"], x["padrao"]) for x in novos})
if rem and not forcar:
    print("BLOQUEADO: Tentativa de remover contratos BLINDADOS ja selados:")
    for a, t in rem:
        print(f" - FALTANDO: {a} -> {t}")
    sys.exit(1)

comb = [] if forcar else antigos[:]
vc = {(x["arquivo"], x["padrao"]) for x in comb}
for it in novos:
    if (it["arquivo"], it["padrao"]) not in vc:
        vc.add((it["arquivo"], it["padrao"]))
        comb.append(it)
comb.sort(key=lambda x: (x["arquivo"], x["padrao"]))

manifest = {
    "versao": 1,
    "repositorio": REPO.name,
    "atualizado_em": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
    "verificador_sha256": sha256_file(VP),
    "obrigatorios": comb,
    "proibidos": atual.get("proibidos", []),
}
manifest["assinatura_hmac"] = hmac.new(chave.encode("utf-8"), canonical_payload(manifest), hashlib.sha256).hexdigest()
MP.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
print(f"OK [{REPO.name}]: Selado com {len(comb)} contratos irrevogaveis.")
