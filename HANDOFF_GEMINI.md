# PASSAGEM DE BASTAO — roboscrap-backend
Gerado em: 2026-12-04 23:39:11

# MANUAL DE CONTINUIDADE PARA A GEMINI — RoboScrap Backend (FastAPI no Render)

> **LEITURA OBRIGATORIA ANTES DE EDITAR QUALQUER CODIGO:**
> Este manual foi criado para garantir que qualquer nova aba da Gemini mantenha a mesma eficiencia sem reescrever, estragar ou desfazer o que ja esta funcionando.

## 1. Regras de Ouro (Inviolaveis)
1. **EDICOES CIRURGICAS APENAS:** Nunca reescreva arquivos inteiros do zero. Faca alteracoes pontuais e preserve 100% do layout visual existente (salvo pedido explicito do usuario).
2. **BLINDAGEM IRREVOGAVEL (COM CHAVE MESTRA):** Todo bloco marcado com `[BLINDADO - ...]` e selado em `scripts/blindagem_irrevogavel.json` **NUNCA pode ser desfeito ou removido**. Pode ser adaptado ou melhorado, mantendo o contrato intacto.
3. **SEMPRE SELAR E VERIFICAR:** Ao criar qualquer nova melhoria:
   - Adicione `[BLINDADO - DESCRICAO CURTA]` no trecho alterado;
   - Rode `python3 scripts/selar_blindagem.py` (adiciona e assina com `~/.cinemax_blindagem.key`);
   - Rode `python3 scripts/verificar_blindagem.py` (valida assinatura HMAC e contratos).
4. **PARIDADE TOTAL MODO TV <-> MODO CELULAR (CineMAX):** O CineMAX e um unico app. Toda melhoria funcional (busca, catalogo, esportes, EPG, cache, botoes, filtros) deve funcionar identica na TV e no Celular — so muda o layout.
5. **REGRAS DE TERMUX (ANDROID):**
   - **NUNCA** use sinais de redirecionamento (`menor-que` ou `maior-que`) em comandos de copia/cola.
   - Sempre empacote patches em comando Python `zlib+base64` com quebra de 72 caracteres por linha e teste idempotencia.
   - Nunca coloque chaves/tokens secretos direto no codigo-fonte.

## 2. Mapa da Infraestrutura
- **CineMAX (`~/app-cinema-35`):** Flutter/Dart (Celular + TCL Android TV), build via GitHub Actions (`roboscrap-creator/app-cinema-35`).
- **Backend (`~/roboscrap-backend`):** Python/FastAPI no Render (`https://roboscrap-backend-l9t8.onrender.com`).
- **Admin (`~/roboscrap`):** Flutter/Dart para curadoria e edicao de midias com busca TMDB.
- **Supabase:** PostgreSQL (`catalogo_midia`, `catalogo_agrupado_view`, `contas_pareamento`, RLS ativo + indices B-tree).
- **VPS OVH + CDN Gcore:** Relay e videos em `https://vps-e2db130e.vps.ovh.ca` + `https://my-site-j3onbxy9.gcorecdn.com`.

## 3. O Que Ja Foi Feito e Blindado (NAO REFAZER DO ZERO)
- **Blocos 11-18:** Espelho leve RAM (`3000` obras + `1000` canais TV), microfone nativo TCL Android TV, mapa O(1) esportes, cache leve de imagens, relay timeout 7s + fallback, `titulo=eq.` indexado, seguranca (sem chave TMDB/GitHub no codigo), guarda global de erros.
- **Bloco 19:** Pareamento 6 digitos TV <-> Celular (`contas_pareamento`).
- **Bloco 20:** VPS Relay em `https://vps-e2db130e.vps.ovh.ca` + `--dart-define=RELAY_KEY`.
- **Bloco 21:** Fila TMDB (max 4 concorrentes) + filtro de URLs quebradas.
- **Bloco 22:** Botao manual **Atualizar** (OTA) nos dois modos (TV e Celular).
- **Bloco 23:** Unificacao total TV <-> Celular (`ehSerieCatalogo`/`ehFilmeCatalogo`, busca nuvem na TV, plataformas oficiais no Celular, `.take(25)` mobile).
- **Bloco 24 + Backend EPG:** EPG do dia todo (`get_simple_data_table`), cruzamento rigoroso de 2 times + horario, app vinculando jogo apenas com canal confirmado no EPG (`EPG ✓`), sem chutes na TV ou Celular.
- **Admin RoboScrap:** Busca TMDB integrada no modal de editar midia.


## Contratos Irrevogaveis Ativos (PROIBIDO REMOVER OU DESFAZER)

- `main.py` -> `[BLINDADO - ADMIN USUARIOS 12H E TOTAL]`
- `main.py` -> `[BLINDADO - EPG DIA TODO RIGOROSO]`
- `main.py` -> `[BLINDADO - HEADERS ANTI 403 M3U]`
- `main.py` -> `[BLINDADO - MULTIPLAS LISTAS POR USUARIO]`
- `main.py` -> `[BLINDADO - REFRESH MAT VIEW AUTOMATICO]`
- `main.py` -> `[BLINDADO - REFRESH VIEW AGRUPADA]`
- `main.py` -> `[BLINDADO - TENDENCIAS TMDB HOJE SEMANA AUTO EM BREVE]`
- `main.py` -> `[BLINDADO - TMDB PLATAFORMAS OFICIAL BR CACHE 6H]`

## Regressoes Proibidas (NUNCA REINTRODUZIR)

- `main.py` -> PROIBIDO `get_short_epg&stream_id={sid}&limit=6` (EPG curto proibido; usar get_simple_data_table)

## Ultimos 12 Commits
```
ef6840a fix(backend): travar fastapi==0.115.12 para corrigir erro 500 de telemetria no Render
e41db7e feat(admin): Bloco 42 - endpoints /admin/usuarios com liberacao 12h ou total
d6af032 feat(tmdb): Bloco 40 - endpoint /tmdb/plataforma/{slug} com 240 titulos BR e lancamentos no topo
f894775 feat(m3u): sync de listas fixas via proxy VPS OVH (anti-403)
e67b105 fix(m3u): adicionar headers VLC/TiviMate/Chrome Android anti-403 nas listas fixas
01092aa feat(backend): Bloco 34 - endpoint /catalog/refresh-mat para atualizar view materializada
1f7353e feat(tmdb): tendencias Hoje/Semana + auto-cadastro Em Breve no Supabase
6838724 fix(epg): EPG dia todo rigoroso + blindagem irrevogavel HMAC + manual Gemini
7bf5a1d fix: refresh view oficial e blindagem anti-regressao
efed64a feat: auditoria continua madrugada 02h-06h
a07f57d chore: semaforo de enriquecimento, root route e filtro de colunas
670b027 feat: enriquecimento pre-catalogo, lotes e deduplicacao nas listas fixas
```

