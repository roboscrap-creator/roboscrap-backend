#!/usr/bin/env python3
import os, sys, json, hmac, hashlib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MANIFEST_PATH = REPO / "scripts" / "blindagem_irrevogavel.json"
KEY_FILE = Path.home() / ".cinemax_blindagem.key"

def sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()

def canonical_payload(data: dict) -> bytes:
    clone = {k: v for k, v in data.items() if k != "assinatura_hmac"}
    return json.dumps(clone, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

def get_master_key() -> str:
    k = os.getenv("BLINDAGEM_MASTER_KEY", "").strip()
    if k:
        return k
    return KEY_FILE.read_text(encoding="utf-8").strip() if KEY_FILE.exists() else ""

if not MANIFEST_PATH.exists():
    print("ERRO FATAL: scripts/blindagem_irrevogavel.json ausente!")
    sys.exit(1)

manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
erros = []

hash_esp = manifest.get("verificador_sha256", "")
if hash_esp and sha256_file(Path(__file__).resolve()) != hash_esp:
    erros.append("VIOLACAO CRITICA: scripts/verificar_blindagem.py adulterado sem Chave Mestra!")

chave = get_master_key()
ass = manifest.get("assinatura_hmac", "")
if chave:
    esp = hmac.new(chave.encode("utf-8"), canonical_payload(manifest), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(ass, esp):
        erros.append("VIOLACAO CRITICA: assinatura HMAC de blindagem_irrevogavel.json INVALIDA!")
elif len(ass) != 64:
    erros.append("VIOLACAO CRITICA: manifesto sem assinatura HMAC valida.")

for r in manifest.get("obrigatorios", []):
    arq = REPO / r["arquivo"]
    if not arq.exists():
        erros.append(f"REGRESSAO: arquivo ausente -> {r['arquivo']} ({r['padrao']})")
    elif r["padrao"] not in arq.read_text(encoding="utf-8", errors="replace"):
        erros.append(f"REGRESSAO IRREVOGAVEL em {r['arquivo']}: removido -> {r['padrao']}")

for r in manifest.get("proibidos", []):
    arq = REPO / r["arquivo"]
    if arq.exists() and r["padrao"] in arq.read_text(encoding="utf-8", errors="replace"):
        erros.append(f"REGRESSAO PROIBIDA em {r['arquivo']}: voltou -> {r['padrao']} ({r.get('motivo','')})")

if erros:
    print("BLOQUEADO PELA BLINDAGEM IRREVOGAVEL:\n - " + "\n - ".join(erros))
    sys.exit(1)

modo = "HMAC VERIFICADO" if chave else "CI sem Secret"
print(f"BLINDAGEM IRREVOGAVEL OK: {len(manifest.get('obrigatorios',[]))} contratos, {len(manifest.get('proibidos',[]))} bloqueios [{modo}].")
