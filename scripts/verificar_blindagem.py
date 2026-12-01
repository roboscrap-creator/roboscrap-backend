#!/usr/bin/env python3
import py_compile, sys
from pathlib import Path

repo = Path(__file__).resolve().parent.parent
main_py = repo / "main.py"
txt = main_py.read_text(encoding="utf-8")
erros = []

if "rpc/exec_sql" in txt:
    erros.append("REGRESSAO: main.py voltou a usar rpc/exec_sql (inexistente). Use rpc/refresh_catalogo_agrupado_view.")
if "rpc/refresh_catalogo_agrupado_view" not in txt:
    erros.append("REGRESSAO: rpc/refresh_catalogo_agrupado_view foi removido de main.py.")
if "def auditoria_status" not in txt:
    erros.append("REGRESSAO: modulo de auditoria continua da madrugada foi removido de main.py.")

try:
    py_compile.compile(str(main_py), doraise=True)
except Exception as e:
    erros.append(f"ERRO SINTAXE main.py: {e}")

if erros:
    print("BLINDAGEM BLOQUEOU O COMMIT:")
    for e in erros:
        print(" - " + e)
    sys.exit(1)

print("OK: Blindagem roboscrap-backend verificada com sucesso!")
