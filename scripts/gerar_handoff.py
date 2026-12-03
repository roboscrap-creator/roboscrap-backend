#!/usr/bin/env python3
import json, subprocess
from pathlib import Path
from datetime import datetime

REPO = Path(__file__).resolve().parent.parent
MANUAL = REPO / "GEMINI_MANUAL.md"
MANIFEST = REPO / "scripts" / "blindagem_irrevogavel.json"
OUT = REPO / "HANDOFF_GEMINI.md"

partes = [f"# PASSAGEM DE BASTAO — {REPO.name}", f"Gerado em: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"]
if MANUAL.exists():
    partes.append(MANUAL.read_text(encoding="utf-8", errors="replace"))
if MANIFEST.exists():
    m = json.loads(MANIFEST.read_text(encoding="utf-8"))
    partes.append("\n## Contratos Irrevogaveis Ativos (PROIBIDO REMOVER OU DESFAZER)\n")
    for r in m.get("obrigatorios", []):
        partes.append(f"- `{r['arquivo']}` -> `{r['padrao']}`")
    if m.get("proibidos"):
        partes.append("\n## Regressoes Proibidas (NUNCA REINTRODUZIR)\n")
        for r in m.get("proibidos", []):
            partes.append(f"- `{r['arquivo']}` -> PROIBIDO `{r['padrao']}` ({r.get('motivo','')})")
try:
    log = subprocess.check_output(["git", "log", "-n", "12", "--oneline"], cwd=REPO, text=True, stderr=subprocess.DEVNULL).strip()
    if log:
        partes.append("\n## Ultimos 12 Commits\n```\n" + log + "\n```\n")
except Exception:
    pass
OUT.write_text("\n".join(partes) + "\n", encoding="utf-8")
print(f"OK: {OUT} atualizado! Envie este arquivo ao abrir uma nova aba da Gemini.")
