import gc
import os
import re
import urllib.parse
from typing import Optional, List
from fastapi.responses import StreamingResponse
from fastapi import Request, FastAPI, HTTPException, BackgroundTasks, Header, Depends
from urllib.parse import urlparse, unquote

APP_SECRET = os.getenv("CINEMAX_APP_SECRET", "").strip()

async def verificar_app_secret(x_app_secret: Optional[str] = Header(default=None)):
    if not APP_SECRET:
        return True  # Modo compatibilidade ate voce definir CINEMAX_APP_SECRET no Render
    if x_app_secret != APP_SECRET:
        raise HTTPException(status_code=401, detail="Acesso não autorizado ao CineMax Backend.")
    return True

from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import httpx


STREAM_EXT_REGEX = re.compile(r'(\.(?:m3u8|ts|mpd|m3u|mp4|mkv|avi)(?:\?[^\s"\'<>]*)?)$', re.IGNORECASE)
DIRECT_STREAM_REGEX = re.compile(r'https?://[^\s"\'<>]+?\.(?:m3u8|ts|mpd|m3u|mp4|mkv|avi)(?:\?[^\s"\'<>]*)?', re.IGNORECASE)

def is_valid_media_link(url: str) -> bool:
    if not url:
        return False
    u = url.strip().lower()
    if u.startswith("magnet:?"):
        return True
    if DIRECT_STREAM_REGEX.search(u):
        return True
    if any(k in u for k in ("/live/", "/stream/", "/hls/", "/dash/", "type=m3u", "output=ts", "output=m3u8")):
        return True
    return False

def detect_stream_format(url: str) -> str:
    u = (url or "").strip().lower()
    if u.startswith("magnet:?"):
        return "MAGNET"
    for ext in ("m3u8", "ts", "mpd", "m3u", "mp4", "mkv", "avi"):
        if re.search(f'\.{ext}(?:\?|$|#|&)', u):
            return ext.upper()
    if "output=ts" in u:
        return "TS"
    if "output=m3u8" in u or "type=m3u" in u:
        return "M3U8"
    return "STREAM"


MAX_M3U_LINES = 4000
MAX_BATCH_ITEMS = 25


def stream_m3u_lines(url: str, max_lines: int = 4000):
    """Lê M3U via HTTP em streaming e para assim que atinge max_lines para poupar RAM."""
    linhas = []
    try:
        with httpx.Client(timeout=20.0, follow_redirects=True) as client:
            with client.stream("GET", url) as resp:
                resp.raise_for_status()
                for line in resp.iter_lines():
                    if not line:
                        continue
                    linhas.append(line.strip())
                    if len(linhas) >= max_lines:
                        break
    except Exception:
        pass
    return linhas


app = FastAPI(title="RoboScrap 4.0 Pro Backend", version="4.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

SUPABASE_URL = os.getenv("SUPABASE_URL", "https://kuziampmbltqdqkqyrlb.supabase.co")
SUPABASE_KEY = os.getenv("SUPABASE_SERVICE_KEY", "")
TMDB_API_KEY = (os.getenv("TMDB_API_KEY") or os.getenv("TMDB_KEY") or "").strip()

INDICE_M3U: List[dict] = []


TERMOS_ADULTOS = (
    "xxx", "porn", "porno", "sexo", "sexy", "adulto", "adultos", "+18", "18+",
    "playboy", "sextreme", "venus", "privê", "prive", "redtube", "xvideos",
    "brazzers", "bangbros", "penthouse", "hustler", "erotic", "erotico",
    "onlyfans", "hot ", "canal adulto", "hotzone", "sexyhot", "sex prive",
)

def eh_conteudo_adulto(titulo: str = "", grupo: str = "", url: str = "") -> bool:
    txt = f" {titulo} {grupo} {url} ".lower()
    return any(t in txt for t in TERMOS_ADULTOS)

DOMINIOS_MORTOS = (
    "0.0.0.0",
    "lh3.googleusercontent.com",
    "dailymotion.com/sec(",
    "staniptv",
    "ntcdn.us",
    "vstreaming.net",
    "popfilmeshd.net",
    "themediafire.club",
    "cdnv12.ec.cx",
    "cdnv18.ec.cx",
)


def sb_headers(custom_key: Optional[str] = None) -> dict:
    key = custom_key or SUPABASE_KEY
    return {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Prefer": "return=representation",
    }


def url_morta(url: str) -> bool:
    u = (url or "").strip()
    if not u:
        return True
    low = u.lower()
    if low.startswith("magnet:?"):
        return not bool(re.match(r"^magnet:\?xt=urn:btih:(?:[a-f0-9]{40}|[a-z2-7]{32})(?:&|$)", low))
    if low.startswith(("http://", "https://")):
        return any(d in low for d in DOMINIOS_MORTOS)
    return True


def extrair_info_magnet(magnet: str) -> dict:
    m_hash = re.search(r"btih:([a-fA-F0-9]{40}|[a-zA-Z2-7]{32})", magnet, re.I)
    info_hash = m_hash.group(1).lower() if m_hash else ""
    parsed = urllib.parse.urlparse(magnet)
    qs = urllib.parse.parse_qs(parsed.query)
    dn = urllib.parse.unquote_plus(qs.get("dn", [""])[0]).strip()
    trackers = qs.get("tr", [])
    return {
        "hash": info_hash,
        "nome_dn": dn,
        "trackers_count": len(trackers),
        "valido": bool(info_hash),
    }


def _limpar_nome_stream(url: str, nome_m3u: str = "", grupo_m3u: str = ""):
    is_magnet = url.lower().strip().startswith("magnet:?")
    bruto = (nome_m3u or "").strip()
    grupo = (grupo_m3u or "").strip().lower()

    if not bruto and is_magnet:
        bruto = extrair_info_magnet(url)["nome_dn"]

    if not bruto:
        slug = url.split("?")[0].rstrip("/").split("/")[-1]
        slug = re.sub(r"\.(?:m3u8|mp4|mkv|avi|ts)$", "", slug, flags=re.I)
        bruto = re.sub(r"[._-]+", " ", slug).strip()

    bruto_norm = re.sub(r"[._]+", " ", bruto)
    texto_analise = f"{bruto_norm} {grupo} {url}"

    if re.search(r"4k|2160|uhd", texto_analise, re.I):
        qual = "4K"
    elif re.search(r"1080|fhd|full\s*hd|alto", texto_analise, re.I):
        qual = "1080p"
    elif re.search(r"720|\bhd\b", texto_analise, re.I):
        qual = "720p"
    elif re.search(r"480|360|\bsd\b|baixo", texto_analise, re.I):
        qual = "SD"
    else:
        qual = "1080p"

    if re.search(r"dual", texto_analise, re.I):
        audio, idiomas = "Dual Áudio", ["PT", "EN"]
    elif re.search(r"\bleg\b|legendado|sub|/\d*leg/", texto_analise, re.I):
        audio, idiomas = "Legendado", ["EN"]
    else:
        audio, idiomas = "Dublado", ["PT"]

    formato = "torrent" if is_magnet else ("m3u8" if ".m3u8" in url.lower() else ("mkv" if ".mkv" in url.lower() else "mp4"))

    m_ep = re.search(r"(?:S|T)\s*(\d{1,2})\s*[\|\-:\.\s]*E(?:P)?\s*(\d{1,3})|(\d{1,2})\s*[xX]\s*(\d{1,3})", bruto_norm, re.I)
    temp_num = int(m_ep.group(1) or m_ep.group(3)) if m_ep else None
    ep_num = int(m_ep.group(2) or m_ep.group(4)) if m_ep else None

    tem_ep = bool(m_ep or re.search(r"\bT\d{1,2}\b|temporada|epis[oó]dio|complete\s*season", bruto_norm, re.I))
    e_canal_grupo = bool(re.search(r"canais|canal|tv\b|ao vivo|esporte|abertos|variedades|24h|infantil|noticias|notícias", grupo, re.I)) and not re.search(r"filme|s[eé]rie|novela|anime|vod", grupo, re.I)
    e_canal_nome = bool(re.search(r"^(?:tv\s|canal\s|globo|sbt|record|band|rede\s?tv|espn|sportv|premiere|combate|telecine|hbo|megapix|tnt|warner|sony|axn|fox|star\s?channel|discovery|natgeo|cartoon|nickelodeon|cnn|globonews)\b", bruto_norm, re.I))

    if tem_ep or re.search(r"s[eé]rie|novela|anime", grupo, re.I):
        cat = "Série"
    elif e_canal_grupo or e_canal_nome:
        cat = "TV Ao Vivo"
    else:
        cat = "Filme"

    limpo = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", bruto_norm)
    limpo = re.sub(r"\b(?:S\d{1,2}\s*E\d{1,2}|\d{1,2}x\d{1,2}|T\d{1,2}|1080p|720p|480p|4k|2160p|fhd|hd|sd|dublado|legendado|dub|leg|nacional|dual|bluray|bdrip|web-?dl|webrip|hdrip|dvdrip|h264|x264|x265|hevc|aac|ac3|5\.1|20\d{2}|19\d{2})\b.*$", " ", limpo, flags=re.I)
    limpo = re.sub(r"\s+", " ", limpo).strip(" -_|:")
    return (limpo or "Sem Título", cat, qual, audio, idiomas, formato, temp_num, ep_num)


def parse_lista_mista(conteudo: str) -> List[dict]:
    itens = []
    linhas = [l.strip() for l in conteudo.splitlines() if l.strip()]
    meta_atual = None

    for linha in linhas:
        if linha.startswith("#EXTINF:"):
            grupo_match = re.search(r'group-title="([^"]*)"', linha, re.I)
            logo_match = re.search(r'tvg-logo="([^"]*)"', linha, re.I)
            nome = linha.split(",")[-1].strip() if "," in linha else ""
            meta_atual = {
                "raw_title": nome,
                "grupo": grupo_match.group(1) if grupo_match else "",
                "logo": logo_match.group(1) if logo_match else "",
            }
        elif linha.startswith("http://") or linha.startswith("https://") or linha.lower().startswith("magnet:?"):
            if url_morta(linha) or eh_conteudo_adulto(meta_atual['raw_title'] if meta_atual else '', meta_atual['grupo'] if meta_atual else '', linha):
                meta_atual = None
                continue
            raw_title = meta_atual["raw_title"] if meta_atual else ""
            grupo = meta_atual["grupo"] if meta_atual else ""
            logo = meta_atual["logo"] if meta_atual else ""
            titulo_limpo, cat, qual, audio, idiomas, formato, temp_num, ep_num = _limpar_nome_stream(linha, raw_title, grupo)
            itens.append({
                "titulo": titulo_limpo,
                "categoria": cat,
                "url_stream": linha,
                "capa_url": logo,
                "resolucao": qual,
                "tipo_audio": audio,
                "idiomas_audio": idiomas,
                "formato": formato,
                "temporada": temp_num,
                "episodio": ep_num,
            })
            meta_atual = None
    return itens


async def buscar_imdb_sugestao(client: httpx.AsyncClient, termo: str) -> dict:
    limpo = re.sub(r"[^a-zA-Z0-9\s]", "", termo).strip().lower()
    if not limpo:
        return {}
    letra = limpo[0]
    q = urllib.parse.quote(limpo[:40])
    try:
        r = await client.get(
            f"https://v3.sg.media-imdb.com/suggestion/{letra}/{q}.json",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=6.0,
        )
        if r.status_code != 200:
            return {}
        for item in (r.json().get("d") or []):
            imdb_id = item.get("id", "")
            if imdb_id.startswith("tt"):
                img_obj = item.get("i") or {}
                return {
                    "imdb_id": imdb_id,
                    "titulo_imdb": item.get("l", ""),
                    "ano_imdb": item.get("y"),
                    "capa_imdb": img_obj.get("imageUrl", ""),
                    "tipo_imdb": "tv" if item.get("qid") in ("tvSeries", "tvMiniSeries") else "movie",
                }
    except Exception:
        pass
    return {}


async def enriquecer_tmdb_e_imdb(client: httpx.AsyncClient, query: str, categoria: str, tmdb_key: str, imdb_id_forcado: str = "") -> dict:
    if categoria == "TV Ao Vivo":
        return {}

    imdb_info = {}
    imdb_id = imdb_id_forcado.strip()
    if not imdb_id and re.match(r"^tt\d{6,10}$", query.strip(), re.I):
        imdb_id = query.strip().lower()

    if not imdb_id:
        imdb_info = await buscar_imdb_sugestao(client, query)
        imdb_id = imdb_info.get("imdb_id", "")

    resultado = {
        "imdb_id": imdb_id,
        "nota_imdb": None,
        "tmdb_id": None,
        "titulo": "",
        "capa_url": imdb_info.get("capa_imdb", ""),
        "banner_url": "",
        "sinopse": "",
        "genero": "",
        "ano": imdb_info.get("ano_imdb") or None,
        "media_type": imdb_info.get("tipo_imdb", ""),
        "achou": bool(imdb_info.get("capa_imdb")),
    }

    if not tmdb_key:
        return resultado

    try:
        top, media_type = None, ""
        if imdb_id:
            r_find = await client.get(
                f"https://api.themoviedb.org/3/find/{imdb_id}",
                params={"api_key": tmdb_key, "external_source": "imdb_id", "language": "pt-BR"},
                timeout=8.0,
            )
            if r_find.status_code == 200:
                df = r_find.json()
                if df.get("movie_results"):
                    top, media_type = df["movie_results"][0], "movie"
                elif df.get("tv_results"):
                    top, media_type = df["tv_results"][0], "tv"

        # [BLINDADO - MATCH EXATO TMDB CATEGORIA] Prioriza titulo exato e categoria correta no TMDB sem trocar por obra parecida.
        wtv=categoria.lower() in ("série","serie","anime","infantil","kids")
        wmv=categoria.lower()=="filme"
        if top is not None and not imdb_id_forcado.strip() and ((wtv and media_type=="movie") or (wmv and media_type=="tv")):top=None
        if top is None and query.strip():
            ep="https://api.themoviedb.org/3/search/"+("tv" if wtv else ("movie" if wmv else "multi"))
            rs=await client.get(ep,params={"api_key":tmdb_key,"query":query.strip(),"language":"pt-BR"},timeout=8.0)
            if rs.status_code==200:
                md="tv" if wtv else ("movie" if wmv else "")
                rl=[x for x in (rs.json().get("results") or []) if (x.get("media_type") or md) in ("movie","tv")]
                import unicodedata as _ud
                def _w(t):return re.sub(r"[^a-z0-9 ]"," ",_ud.normalize("NFKD",str(t or "").lower()).encode("ascii","ignore").decode()).split()
                qw=_w(query);qs=" ".join(qw)
                def _sc(x):
                    mt=x.get("media_type") or md;bt=-9999.0
                    for cd in (x.get("title"),x.get("name"),x.get("original_title"),x.get("original_name")):
                        cw=_w(cd)
                        if not cw:continue
                        sc=1000.0 if " ".join(cw)==qs else (200.0+100.0*len(qw)/max(1,len(cw)) if qw and all(w in cw for w in qw) else -500.0)
                        if sc>bt:bt=sc
                    if (wtv and mt=="tv") or (wmv and mt=="movie"):bt+=500.0
                    return bt+min(float(x.get("popularity") or 0),50.0)
                if rl:
                    rl.sort(key=_sc,reverse=True)
                    if _sc(rl[0])>0:top=rl[0];media_type=top.get("media_type") or md or "movie"

        if top:
            tmdb_id = top.get("id")
            poster = f"https://image.tmdb.org/t/p/w500{top['poster_path']}" if top.get("poster_path") else resultado["capa_url"]
            banner = f"https://image.tmdb.org/t/p/original{top['backdrop_path']}" if top.get("backdrop_path") else ""
            data_lanc = str(top.get("release_date") or top.get("first_air_date") or "")
            vote = top.get("vote_average")
            generos_str = ""

            if tmdb_id and media_type:
                try:
                    direcao_str, elenco_str, classif_str = "", "", ""
                    r_det = await client.get(
                        f"https://api.themoviedb.org/3/{media_type}/{tmdb_id}",
                        params={
                            "api_key": tmdb_key,
                            "language": "pt-BR",
                            "append_to_response": "external_ids,credits,release_dates,content_ratings",
                        },
                        timeout=8.0,
                    )
                    if r_det.status_code == 200:
                        det = r_det.json()
                        generos_str = ", ".join([g.get("name", "") for g in (det.get("genres") or []) if g.get("name")])
                        ext_imdb = (det.get("external_ids") or {}).get("imdb_id")
                        if ext_imdb:
                            imdb_id = ext_imdb
                        cred = det.get("credits") or {}
                        if media_type == "movie":
                            dirs = [c.get("name") for c in (cred.get("crew") or []) if c.get("job") == "Director" and c.get("name")]
                        else:
                            dirs = [c.get("name") for c in (det.get("created_by") or []) if c.get("name")]
                            if not dirs:
                                dirs = [c.get("name") for c in (cred.get("crew") or []) if c.get("job") in ("Director", "Executive Producer") and c.get("name")]
                        direcao_str = ", ".join(dict.fromkeys(dirs[:2]))
                        cast_list = [c.get("name") for c in (cred.get("cast") or [])[:5] if c.get("name")]
                        elenco_str = ", ".join(cast_list)
                        if media_type == "movie":
                            for pais in ("BR", "US"):
                                for item_rd in (det.get("release_dates") or {}).get("results") or []:
                                    if item_rd.get("iso_3166_1") == pais:
                                        certs = [x.get("certification", "").strip() for x in (item_rd.get("release_dates") or []) if x.get("certification", "").strip()]
                                        if certs:
                                            classif_str = certs[0]
                                            break
                                if classif_str:
                                    break
                        else:
                            for pais in ("BR", "US"):
                                for item_cr in (det.get("content_ratings") or {}).get("results") or []:
                                    if item_cr.get("iso_3166_1") == pais and (item_cr.get("rating") or "").strip():
                                        classif_str = item_cr["rating"].strip()
                                        break
                                if classif_str:
                                    break
                except Exception:
                    pass

            sinopse_base = (top.get("overview") or "").strip()
            partes_rodape = []
            if classif_str:
                partes_rodape.append(f"Classificação: {classif_str}")
            if direcao_str:
                partes_rodape.append(f"Direção: {direcao_str}")
            if elenco_str:
                partes_rodape.append(f"Elenco: {elenco_str}")
            sinopse_final = f"{sinopse_base}\n\n{' • '.join(partes_rodape)}".strip() if partes_rodape else sinopse_base
            resultado.update({
                "imdb_id": imdb_id,
                "nota_imdb": round(float(vote), 1) if vote else None,
                "tmdb_id": tmdb_id,
                "titulo": top.get("title") or top.get("name") or "",
                "capa_url": poster,
                "banner_url": banner,
                "sinopse": sinopse_final,
                "genero": generos_str,
                "direcao": direcao_str,
                "elenco": elenco_str,
                "classificacao": classif_str,
                "ano": int(data_lanc[:4]) if len(data_lanc) >= 4 and data_lanc[:4].isdigit() else resultado["ano"],
                "media_type": media_type,
                "achou": bool(poster),
            })
    except Exception:
        pass

    return resultado


class ImportarM3URequest(BaseModel):
    m3u_url: str
    limite: int = 30
    aprovado_direto: bool = False
    supabase_key: Optional[str] = None
    tmdb_key: Optional[str] = None


class BuscarLinkRequest(BaseModel):
    titulo: str
    m3u_url: Optional[str] = None


class BuscarMetadadosReq(BaseModel):
    query: str
    categoria: str = "Filme"
    tmdb_key: Optional[str] = None


class AnalisarTorrentReq(BaseModel):
    magnet_url: str
    tmdb_key: Optional[str] = None


class ExtrairSiteReq(BaseModel):
    site_url: str


class LoteInteligenteReq(BaseModel):
    fonte_url: str
    offset: int = 0
    limite: int = 100
    filtro: str = ""
    auto_aprovar: bool = True
    supabase_url: str = ""
    supabase_key: str = ""
    tmdb_key: str = ""


@app.get("/")
async def root_status():
    return {"ok": True, "service": "RoboScrap Backend"}

def parse_m3u_or_text_content(conteudo: str) -> list:
    linhas = [l.strip() for l in conteudo.splitlines() if l.strip()]
    itens = []
    meta_atual = {}
    for linha in linhas:
        if linha.startswith("#EXTM3U"):
            continue
        if linha.startswith("#EXTINF:"):
            # Extrai atributos tvg-logo, group-title e título após a última vírgula
            logo_m = re.search(r'tvg-logo="([^"]*)"', linha, re.IGNORECASE)
            group_m = re.search(r'group-title="([^"]*)"', linha, re.IGNORECASE)
            titulo = linha.split(",")[-1].strip() if "," in linha else "Canal / Mídia"
            meta_atual = {
                "titulo": titulo,
                "capa": logo_m.group(1).strip() if logo_m else "",
                "grupo": group_m.group(1).strip() if group_m else "",
            }
            continue
        if linha.startswith("#"):
            continue

        # Pode ser uma linha pura com URL ou "Nome | URL"
        url_candidata = linha
        titulo_inline = ""
        if "|" in linha and "http" in linha:
            partes = linha.split("|", 1)
            if partes[1].strip().startswith(("http://", "https://", "magnet:?")):
                titulo_inline = partes[0].strip()
                url_candidata = partes[1].strip()

        if not is_valid_media_link(url_candidata):
            # Procura links embutidos dentro de texto solto
            encontrados = DIRECT_STREAM_REGEX.findall(linha) + re.findall(r'magnet:\?xt=urn:btih:[a-zA-Z0-9]+[^\s"\'<>]*', linha)
            for u in encontrados:
                fmt = detect_stream_format(u)
                itens.append({
                    "titulo": meta_atual.get("titulo") or titulo_inline or _limpar_nome_stream(u.split("/")[-1]),
                    "url": u,
                    "formato": fmt,
                    "tipo": "tv" if fmt in ("TS", "M3U8", "MPD") else "filme",
                    "grupo": meta_atual.get("grupo", ""),
                    "capa": meta_atual.get("capa", ""),
                })
            meta_atual = {}
            continue

        fmt = detect_stream_format(url_candidata)
        titulo_final = meta_atual.get("titulo") or titulo_inline
        if not titulo_final:
            raw_name = unquote(url_candidata.split("?")[0].rstrip("/").split("/")[-1])
            titulo_final = _limpar_nome_stream(re.sub(r'\.(m3u8|ts|mpd|m3u|mp4|mkv|avi)$', '', raw_name, flags=re.IGNORECASE)) or f"Stream {fmt}"

        grupo_low = (meta_atual.get("grupo") or "").lower()
        tit_low = titulo_final.lower()
        if any(k in grupo_low for k in ("serie", "série", "series", "séries", "novela", "anime")) or re.search(r's\d{1,2}e\d{1,2}|\d{1,2}x\d{1,2}', tit_low):
            tipo = "serie"
        elif any(k in grupo_low for k in ("filme", "filmes", "movie", "movies", "vod", "cinema")) or fmt in ("MAGNET", "MP4", "MKV", "AVI"):
            tipo = "filme"
        else:
            # Verifica se o titulo possui ano (19xx/20xx) ou padrao de VOD/Serie antes de classificar .ts como TV
            if re.search(r'\b(19\d{2}|20\d{2})\b', tit_low) or any(k in tit_low for k in ("dublado", "legendado", "dual", "1080p", "720p", "4k", "bluray", "web-dl")):
                tipo = "filme"
            else:
                tipo = "tv" if fmt in ("TS", "M3U8", "MPD", "M3U") else "filme"

        itens.append({
            "titulo": titulo_final,
            "url": url_candidata,
            "formato": fmt,
            "tipo": tipo,
            "grupo": meta_atual.get("grupo", ""),
            "capa": meta_atual.get("capa", ""),
        })
        meta_atual = {}
    return itens

@app.post("/parsear-lista-conteudo")
async def parsear_lista_conteudo(payload: dict):
    conteudo = (payload.get("conteudo") or "").strip()
    if not conteudo:
        raise HTTPException(status_code=400, detail="Conteúdo vazio")
    itens = parse_m3u_or_text_content(conteudo)
    gc.collect()
    return {"total": len(itens), "itens": itens}

@app.get("/ping")
async def healthcheck():
    return {
        "status": "online",
        "service": "RoboScrap 4.0 Pro Backend (M3U + Torrent P2P + TMDB/IMDb)",
        "itens_indexados": len(INDICE_M3U),
    }


@app.post("/buscar-metadados")
async def buscar_metadados(req: BuscarMetadadosReq):
    tmdb_key = req.tmdb_key or TMDB_API_KEY
    async with httpx.AsyncClient(follow_redirects=True) as client:
        meta = await enriquecer_tmdb_e_imdb(client, req.query, req.categoria, tmdb_key)
        return {"ok": True, "metadados": meta}


@app.post("/analisar-torrent")
async def analisar_torrent(req: AnalisarTorrentReq):
    magnet = req.magnet_url.strip()
    if not magnet.lower().startswith("magnet:?xt=urn:btih:"):
        raise HTTPException(status_code=400, detail="Link negado: obrigatório prefixo magnet:?xt=urn:btih:")
    info_mag = extrair_info_magnet(magnet)
    if not info_mag["valido"]:
        raise HTTPException(status_code=400, detail="Magnet link sem info_hash (btih) válido.")

    titulo_limpo, cat, qual, audio, idiomas, formato, temp_num, ep_num = _limpar_nome_stream(magnet)
    tmdb_key = req.tmdb_key or TMDB_API_KEY
    async with httpx.AsyncClient(follow_redirects=True) as client:
        meta = await enriquecer_tmdb_e_imdb(client, titulo_limpo, cat, tmdb_key)

    return {
        "ok": True,
        "torrent": info_mag,
        "parsed": {
            "titulo": meta.get("titulo") or titulo_limpo,
            "categoria": "Série" if meta.get("media_type") == "tv" else ("Filme" if meta.get("media_type") == "movie" else cat),
            "resolucao": qual,
            "tipo_audio": audio,
            "idiomas_audio": idiomas,
            "formato": "torrent",
            "temporada": temp_num,
            "episodio": ep_num,
        },
        "metadados": meta,
    }


async def processar_importacao_m3u(req: ImportarM3URequest):
    sb_key = req.supabase_key or SUPABASE_KEY
    tmdb_key = req.tmdb_key or TMDB_API_KEY
    async with httpx.AsyncClient(follow_redirects=True) as client:
        resp = await client.get(req.m3u_url, timeout=25.0)
        resp.raise_for_status()
        itens = parse_lista_mista(resp.text)
        global INDICE_M3U
        INDICE_M3U = itens

        for item in itens[: req.limite]:
            meta = await enriquecer_tmdb_e_imdb(client, item["titulo"], item["categoria"], tmdb_key)
            payload = {
                "tmdb_id": meta.get("tmdb_id"),
                "titulo": meta.get("titulo") or item["titulo"],
                "categoria": item["categoria"],
                "temporada": item.get("temporada"),
                "episodio": item.get("episodio"),
                "url_stream": item["url_stream"],
                "formato": item["formato"],
                "capa_url": meta.get("capa_url") or item["capa_url"],
                "banner_url": meta.get("banner_url", ""),
                "sinopse": meta.get("sinopse", ""),
                "genero": meta.get("genero") or "Ação, Aventura",
                "ano": meta.get("ano"),
                "nota_imdb": meta.get("nota_imdb"),
                "resolucao": item["resolucao"],
                "tipo_audio": item["tipo_audio"],
                "idiomas_audio": item["idiomas_audio"],
                "aprovado": req.aprovado_direto,
                "link_ativo": True,
            }
            if sb_key and not url_morta(payload.get("url_stream", "")):
                await client.post(f"{SUPABASE_URL}/rest/v1/catalogo_midia", headers=sb_headers(sb_key), json=payload, timeout=10.0)


@app.post("/importar-m3u")
async def importar_m3u(req: ImportarM3URequest, background_tasks: BackgroundTasks):
    background_tasks.add_task(processar_importacao_m3u, req)
    return {"ok": True, "mensagem": f"Importação M3U/Torrent iniciada em segundo plano (até {req.limite} itens)."}


@app.post("/buscar-link")
async def buscar_link(req: BuscarLinkRequest):
    global INDICE_M3U
    async with httpx.AsyncClient(follow_redirects=True) as client:
        if req.m3u_url:
            resp = await client.get(req.m3u_url, timeout=20.0)
            resp.raise_for_status()
            INDICE_M3U = parse_lista_mista(resp.text)
        termo = req.titulo.lower().strip()
        candidatos = [i for i in INDICE_M3U if termo in i["titulo"].lower()]
        return {"ok": True, "resultados": candidatos[:8]}


@app.post("/verificar-links")
async def verificar_links(supabase_key: Optional[str] = None):
    sb_key = supabase_key or SUPABASE_KEY
    if not sb_key:
        raise HTTPException(status_code=400, detail="SUPABASE_SERVICE_KEY não configurada.")
    inativos = 0
    async with httpx.AsyncClient(follow_redirects=True) as client:
        res = await client.get(f"{SUPABASE_URL}/rest/v1/catalogo_midia?select=id,url_stream,link_ativo", headers=sb_headers(sb_key), timeout=15.0)
        for item in res.json():
            url = (item.get("url_stream") or "").strip()
            if not url:
                continue
            if url_morta(url):
                ativo = False
            elif url.lower().startswith("magnet:?xt=urn:btih:"):
                ativo = True
            else:
                try:
                    chk = await client.get(url, headers={"Range": "bytes=0-512", "User-Agent": "Mozilla/5.0"}, timeout=7.0)
                    ativo = chk.status_code < 400
                except Exception:
                    ativo = False
            if ativo != item.get("link_ativo", True):
                await client.patch(f"{SUPABASE_URL}/rest/v1/catalogo_midia?id=eq.{item['id']}", headers=sb_headers(sb_key), json={"link_ativo": ativo}, timeout=10.0)
                if not ativo:
                    inativos += 1
    return {"ok": True, "links_desativados": inativos}


@app.post("/extrair-site")
async def extrair_site(req: ExtrairSiteReq):
    url_alvo = req.site_url.strip()
    if not url_alvo.startswith("http"):
        url_alvo = "https://" + url_alvo
    headers = {"User-Agent": "Mozilla/5.0 (Linux; Android 14; Mobile) AppleWebKit/537.36 Chrome/124.0.0.0 Mobile Safari/537.36", "Referer": url_alvo}
    padrao_stream = re.compile(r'https?://[^\s"\'<>\\]+\.(?:m3u8|mp4|mkv)(?:\?[^\s"\'<>\\]*)?', re.I)
    padrao_magnet = re.compile(r'magnet:\?xt=urn:btih:[^\s"\'<>\\]+', re.I)
    padrao_iframe = re.compile(r'<iframe[^>]+src=["\'](https?://[^"\']+)["\']', re.I)
    encontrados, vistos = [], set()

    def extrair_de_html(texto_html: str, origem: str):
        limpo = texto_html.replace("\\/", "/").replace("&amp;", "&")
        for m in padrao_magnet.findall(limpo):
            if m not in vistos:
                vistos.add(m)
                info_m = extrair_info_magnet(m)
                qual = "4K" if "2160" in m or "4k" in m.lower() else ("1080p" if "1080" in m else "720p")
                encontrados.append({"url_stream": m, "titulo": info_m["nome_dn"], "formato": "TORRENT (Magnet)", "qualidade": qual, "origem": origem})
        for m in padrao_stream.findall(limpo):
            if m not in vistos and not url_morta(m):
                vistos.add(m)
                qual = "4K" if "2160" in m or "4k" in m.lower() else ("1080p" if "1080" in m else ("720p" if "720" in m else "HD"))
                encontrados.append({"url_stream": m, "formato": "HLS (.m3u8)" if ".m3u8" in m.lower() else "MP4/MKV", "qualidade": qual, "origem": origem})

    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=20.0) as client:
            res = await client.get(url_alvo, headers=headers)
            html = res.text
            m_titulo = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.DOTALL)
            titulo_pagina = re.sub(r"\s+", " ", m_titulo.group(1)).strip() if m_titulo else url_alvo
            extrair_de_html(html, "pagina_principal")
            if not encontrados:
                for ifr in padrao_iframe.findall(html)[:3]:
                    try:
                        r_ifr = await client.get(ifr, headers={**headers, "Referer": url_alvo}, timeout=12.0)
                        extrair_de_html(r_ifr.text, "iframe_player")
                    except Exception:
                        pass
        return {"ok": True, "titulo_pagina": titulo_pagina, "total": len(encontrados), "streams": encontrados}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erro ao ler site: {str(e)}")


_status_lote = {"rodando": False, "mensagem": "Nenhum lote executado ainda."}


async def _processar_lote_bg(req: LoteInteligenteReq):
    global _status_lote
    sb_url = (req.supabase_url or os.getenv("SUPABASE_URL", "https://kuziampmbltqdqkqyrlb.supabase.co")).rstrip("/")
    sb_key = req.supabase_key or os.getenv("SUPABASE_SERVICE_KEY", "")
    tmdb_key = req.tmdb_key or (os.getenv("TMDB_API_KEY") or os.getenv("TMDB_KEY") or "").strip()
    if not sb_key:
        _status_lote = {"rodando": False, "mensagem": "Erro: SUPABASE_KEY ausente."}
        return

    fonte = req.fonte_url.strip()
    if "gist.github.com/" in fonte and "/raw" not in fonte:
        fonte = fonte.rstrip("/") + "/raw"

    _status_lote = {"rodando": True, "mensagem": "Baixando fonte (M3U/Torrent) e verificando catálogo..."}
    headers_sb = {"apikey": sb_key, "Authorization": f"Bearer {sb_key}", "Content-Type": "application/json"}

    try:
        async with httpx.AsyncClient(timeout=45.0, follow_redirects=True) as client:
            dados_exist, offset_db = [], 0
            while True:
                r_pag = await client.get(f"{sb_url}/rest/v1/catalogo_midia?select=url_stream&order=id.asc", headers={**headers_sb, "Range": f"{offset_db}-{offset_db+999}"})
                if r_pag.status_code not in (200, 206):
                    break
                lote_pag = r_pag.json() or []
                dados_exist.extend(lote_pag)
                if len(lote_pag) < 1000:
                    break
                offset_db += 1000

            r_cols = await client.get(f"{sb_url}/rest/v1/catalogo_midia?select=*&limit=1", headers=headers_sb)
            sample_cols = r_cols.json() if r_cols.status_code == 200 else []
            colunas_validas = set(sample_cols[0].keys()) if sample_cols else {"titulo", "categoria", "url_stream", "capa_url", "banner_url", "sinopse", "genero", "ano", "aprovado", "link_ativo"}
            urls_existentes = {item.get("url_stream", "").strip() for item in dados_exist}

            r_src = await client.get(fonte, headers={"User-Agent": "Mozilla/5.0"})
            if r_src.status_code != 200:
                _status_lote = {"rodando": False, "mensagem": f"Erro ao baixar lista (HTTP {r_src.status_code})."}
                return

            texto = r_src.text
            itens_brutos, ultimo_nome, ultimo_grupo = [], "", ""
            for linha in texto.splitlines():
                l = linha.strip()
                if l.startswith("#EXTINF"):
                    ultimo_nome = l.split(",")[-1].strip()
                    m_grp = re.search(r'group-title="([^"]*)"', l, flags=re.I)
                    ultimo_grupo = m_grp.group(1).strip() if m_grp else ""
                elif l.startswith("http") or l.lower().startswith("magnet:?"):
                    if not url_morta(l) and not eh_conteudo_adulto(ultimo_nome, ultimo_grupo, l):
                        itens_brutos.append((l, ultimo_nome, ultimo_grupo))
                    ultimo_nome, ultimo_grupo = "", ""

            if not itens_brutos:
                encontrados_http = re.findall(r'https?://[^\s"\'<>]+\.(?:m3u8|mp4|mkv)(?:\?[^\s"\'<>]*)?', texto, flags=re.I)
                encontrados_mag = re.findall(r'magnet:\?xt=urn:btih:[^\s"\'<>]+', texto, flags=re.I)
                todos_links = [u for u in dict.fromkeys(encontrados_mag + encontrados_http) if not url_morta(u)]
                itens_brutos = [(u, "", "") for u in todos_links]

            filtro_low = req.filtro.strip().lower()
            candidatos, vistos = [], set()
            for u, nome_m3u, grupo_m3u in itens_brutos:
                u_clean = u.strip()
                if u_clean in urls_existentes or u_clean in vistos:
                    continue
                if filtro_low and filtro_low not in u_clean.lower() and filtro_low not in nome_m3u.lower() and filtro_low not in grupo_m3u.lower():
                    continue
                vistos.add(u_clean)
                candidatos.append((u_clean, nome_m3u, grupo_m3u))
                if req.limite > 0 and len(candidatos) >= req.limite:
                    break

            total = len(candidatos)
            if total == 0:
                _status_lote = {"rodando": False, "mensagem": f"Concluído: {len(itens_brutos)} links lidos, 0 novos."}
                return

            cache_meta, publicados, curadoria, buffer_lote = {}, 0, 0, []
            for idx, (u, nome_m3u, grupo_m3u) in enumerate(candidatos, 1):
                if idx % 10 == 0 or idx == 1:
                    _status_lote = {"rodando": True, "mensagem": f"Processando {idx}/{total} (Publicados: {publicados} | Curadoria: {curadoria})..."}

                titulo_limpo, categoria, qual, audio, idiomas, formato, temp_num, ep_num = _limpar_nome_stream(u, nome_m3u, grupo_m3u)
                chave_cache = f"{categoria}:{titulo_limpo.lower()}"
                meta = cache_meta.get(chave_cache)
                if meta is None:
                    meta = await enriquecer_tmdb_e_imdb(client, titulo_limpo, categoria, tmdb_key)
                    if not meta.get("titulo"):
                        meta["titulo"] = titulo_limpo
                    cache_meta[chave_cache] = meta

                if categoria != "TV Ao Vivo":
                    if meta.get("media_type") == "tv":
                        categoria = "Série"
                    elif meta.get("media_type") == "movie":
                        categoria = "Filme"

                aprovado_auto = bool(req.auto_aprovar and meta.get("achou"))
                titulo_final = meta.get("titulo") or titulo_limpo
                item_raw = {
                    "tmdb_id": meta.get("tmdb_id"),
                    "nota_imdb": meta.get("nota_imdb"),
                    "titulo": titulo_final,
                    "categoria": categoria,
                    "serie_nome": titulo_final if categoria == "Série" else None,
                    "temporada": temp_num,
                    "episodio": ep_num,
                    "url_stream": u,
                    "formato": formato,
                    "resolucao": qual,
                    "tipo_audio": audio,
                    "idiomas_audio": idiomas,
                    "capa_url": meta.get("capa_url") or "",
                    "banner_url": meta.get("banner_url") or "",
                    "sinopse": meta.get("sinopse") or "",
                    "genero": meta.get("genero") or "Ação, Aventura",
                    "ano": meta.get("ano") or None,
                    "aprovado": aprovado_auto,
                    "link_ativo": True,
                }
                if not url_morta(item_raw.get("url_stream", "")):
                    buffer_lote.append({k: v for k, v in item_raw.items() if k in colunas_validas})

                if len(buffer_lote) >= 20 or idx == total:
                    r_ins = await client.post(f"{sb_url}/rest/v1/catalogo_midia", headers={**headers_sb, "Prefer": "return=minimal"}, json=buffer_lote)
                    if r_ins.status_code in (200, 201):
                        for item in buffer_lote:
                            if item["aprovado"]:
                                publicados += 1
                            else:
                                curadoria += 1
                    buffer_lote = []

            _status_lote = {"rodando": False, "mensagem": f"Lote finalizado! {publicados} publicados direto e {curadoria} em Curadoria (lidos: {len(itens_brutos)})."}
    except Exception as e:
        _status_lote = {"rodando": False, "mensagem": f"Erro no lote: {e}"}


@app.post("/importar-lote-inteligente")
async def importar_lote_inteligente(req: LoteInteligenteReq, background_tasks: BackgroundTasks):
    if _status_lote.get("rodando"):
        return {"ok": False, "mensagem": "Já existe um lote rodando no servidor."}
    background_tasks.add_task(_processar_lote_bg, req)
    return {"ok": True, "mensagem": "Importação inteligente (M3U + Torrent + TMDB/IMDb) iniciada no Render!"}


@app.get("/status-lote")
async def status_lote():
    return _status_lote


# === TORBOX CLOUD STREAMING ===
import os as _tb_os
import re as _tb_re
import time as _tb_time
import asyncio as _tb_asyncio
import httpx as _tb_httpx
from pydantic import BaseModel as _TBBaseModel
from fastapi import HTTPException as _TBHTTPException

_TB_CACHE: dict[str, dict] = {}
_TB_LOCKS: dict[str, _tb_asyncio.Lock] = {}
_TB_TTL_SECONDS = 4 * 3600  # 4 horas de cache por torrent


class _TorBoxRequest(_TBBaseModel):
    magnet: str



# rota /ping duplicada removida
@app.get("/ping-check")
async def health_ping():
    return {"ok": True, "service": "roboscrap-backend"}

async def _obter_link_bruto_torbox(magnet: str, info_hash: str) -> tuple[str, str, str]:
    api_key = _tb_os.getenv("TORBOX_API_KEY", "").strip()
    if not api_key:
        raise _TBHTTPException(status_code=500, detail="TORBOX_API_KEY nao configurada")

    agora = _tb_time.time()
    cached = _TB_CACHE.get(info_hash)
    if cached and cached.get("raw_url") and cached["exp"] > agora:
        return cached["raw_url"], cached["file_name"], "torbox-cache"

    lock = _TB_LOCKS.setdefault(info_hash, _tb_asyncio.Lock())
    async with lock:
        agora = _tb_time.time()
        cached = _TB_CACHE.get(info_hash)
        if cached and cached.get("raw_url") and cached["exp"] > agora:
            return cached["raw_url"], cached["file_name"], "torbox-cache"

        tb_base = "https://api.torbox.app/v1/api"
        headers = {"Authorization": f"Bearer {api_key}"}

        async with _tb_httpx.AsyncClient(timeout=20.0) as client:
            add_res = await client.post(
                f"{tb_base}/torrents/createtorrent",
                headers=headers,
                data={"magnet": magnet, "seed": "1", "allow_zip": "false"},
            )
            add_data = add_res.json()
            if not add_data.get("success") and "ALREADY" not in str(add_data.get("detail", "")).upper():
                raise _TBHTTPException(status_code=400, detail=f"Erro TorBox: {add_data.get('detail')}")

            torrent_id = (add_data.get("data") or {}).get("torrent_id")
            file_id = None
            file_name = "video.mkv"

            for _ in range(15):
                list_res = await client.get(f"{tb_base}/torrents/mylist?bypass_cache=true", headers=headers)
                items = list_res.json().get("data") or []
                alvo = next(
                    (
                        t for t in items
                        if (torrent_id and t.get("id") == torrent_id)
                        or (info_hash and info_hash in str(t.get("hash", "")).lower())
                    ),
                    None,
                )
                if alvo and alvo.get("files"):
                    torrent_id = alvo["id"]
                    videos = [
                        f for f in alvo["files"]
                        if str(f.get("name", "")).lower().endswith((".mkv", ".mp4", ".avi", ".ts"))
                    ]
                    escolhido = max(videos or alvo["files"], key=lambda x: x.get("size", 0))
                    file_id = escolhido["id"]
                    file_name = escolhido.get("short_name") or escolhido.get("name", "video.mkv")
                    break
                await _tb_asyncio.sleep(0.8)

            if not torrent_id or file_id is None:
                raise _TBHTTPException(status_code=404, detail="Torrent ainda baixando na nuvem TorBox.")

            dl_res = await client.get(
                f"{tb_base}/torrents/requestdl",
                headers=headers,
                params={"token": api_key, "torrent_id": torrent_id, "file_id": file_id},
            )
            dl_data = dl_res.json()
            raw_url = dl_data.get("data")
            if not dl_data.get("success") or not raw_url:
                raise _TBHTTPException(status_code=502, detail="Falha ao gerar link HTTPS no TorBox")

            _TB_CACHE[info_hash] = {
                "raw_url": raw_url,
                "magnet": magnet,
                "file_name": file_name,
                "exp": _tb_time.time() + _TB_TTL_SECONDS,
            }
            return raw_url, file_name, "torbox"

@app.api_route("/cdn-stream/{info_hash}", methods=["GET", "HEAD"])
async def cdn_stream_proxy(info_hash: str, request: Request):
    clean_hash = _tb_re.sub(r"[^a-zA-Z0-9]", "", info_hash).lower()
    if len(clean_hash) < 32:
        raise _TBHTTPException(status_code=400, detail="info_hash inválido")

    cached = _TB_CACHE.get(clean_hash)
    magnet = (cached or {}).get("magnet") or f"magnet:?xt=urn:btih:{clean_hash}"
    raw_url, file_name, _ = await _obter_link_bruto_torbox(magnet, clean_hash)

    req_headers = {"User-Agent": "CineMAX-CDN-Origin/1.0"}
    range_header = request.headers.get("range")
    if range_header:
        req_headers["Range"] = range_header

    client = _tb_httpx.AsyncClient(timeout=None, follow_redirects=True)
    upstream_req = client.build_request(request.method, raw_url, headers=req_headers)
    upstream_resp = await client.send(upstream_req, stream=True)

    if upstream_resp.status_code in (403, 404, 410):
        await upstream_resp.aclose()
        await client.aclose()
        _TB_CACHE.pop(clean_hash, None)
        raw_url, file_name, _ = await _obter_link_bruto_torbox(magnet, clean_hash)
        client = _tb_httpx.AsyncClient(timeout=None, follow_redirects=True)
        upstream_req = client.build_request(request.method, raw_url, headers=req_headers)
        upstream_resp = await client.send(upstream_req, stream=True)

    resp_headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "public, max-age=86400, s-maxage=86400",
        "Access-Control-Allow-Origin": "*",
    }
    for h in ("content-length", "content-range", "content-type", "etag", "last-modified"):
        if h in upstream_resp.headers:
            resp_headers[h.title()] = upstream_resp.headers[h]
    if "Content-Type" not in resp_headers:
        resp_headers["Content-Type"] = "video/mp4" if file_name.lower().endswith(".mp4") else "video/x-matroska"

    async def iter_chunks():
        try:
            async for chunk in upstream_resp.aiter_bytes(chunk_size=262144):
                yield chunk
        finally:
            await upstream_resp.aclose()
            await client.aclose()

    return StreamingResponse(
        iter_chunks(),
        status_code=upstream_resp.status_code,
        headers=resp_headers,
    )

@app.post("/stream-torbox", dependencies=[Depends(verificar_app_secret)])
async def stream_torbox(req: _TorBoxRequest):
    if not (req.magnet or "").strip().lower().startswith("magnet:?xt=urn:btih:"):
        raise _TBHTTPException(status_code=400, detail="Link negado: obrigatório prefixo magnet:?xt=urn:btih:")

    m = _tb_re.search(r"btih:([a-zA-Z0-9]{32,40})", req.magnet, _tb_re.IGNORECASE)
    info_hash = m.group(1).lower() if m else req.magnet.strip()

    raw_url, file_name, source = await _obter_link_bruto_torbox(req.magnet.strip(), info_hash)
    cdn_host = (_tb_os.getenv("GCORE_CDN_HOST", "") or "my-site-nxygruop.gcorecdn.com").strip().removeprefix("https://").removeprefix("http://").rstrip("/")
    stream_url = f"https://{cdn_host}/cdn-stream/{info_hash}" if cdn_host else raw_url

    return {"url": stream_url, "file_name": file_name, "source": f"{source}+gcore"}

# ==========================================
# BUSCA E CONVERSAO DE LEGENDAS ONLINE
# ==========================================
import re

@app.get("/legendas/buscar", dependencies=[Depends(verificar_app_secret)])
async def buscar_legendas(
    titulo: str = "",
    tmdb_id: str = "",
    tipo: str = "movie",
    temporada: int = 0,
    episodio: int = 0,
):
    resultados = []
    imdb_id = ""
    tmdb_key = os.getenv("TMDB_API_KEY", "")

    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
        # 1. Converte TMDB ID para IMDb ID (se disponivel) para busca exata
        if tmdb_id and tmdb_key:
            media_type = "tv" if ("serie" in tipo.lower() or "tv" in tipo.lower() or temporada > 0) else "movie"
            try:
                r_ext = await client.get(
                    f"https://api.themoviedb.org/3/{media_type}/{tmdb_id}/external_ids",
                    params={"api_key": tmdb_key},
                )
                if r_ext.status_code == 200:
                    imdb_id = r_ext.json().get("imdb_id") or ""
            except Exception:
                pass

        # 2. Consulta catalogo aberto do OpenSubtitles v3 via IMDb ID
        if imdb_id:
            if temporada > 0 and episodio > 0:
                sub_url = f"https://opensubtitles-v3.strem.io/subtitles/series/{imdb_id}:{temporada}:{episodio}.json"
            else:
                sub_url = f"https://opensubtitles-v3.strem.io/subtitles/movie/{imdb_id}.json"
            try:
                r_sub = await client.get(sub_url)
                if r_sub.status_code == 200:
                    subs = r_sub.json().get("subtitles", [])
                    for idx, s in enumerate(subs):
                        lang = (s.get("lang") or "").lower()
                        if any(k in lang for k in ["por", "pob", "pt", "eng", "spa"]):
                            label_lang = "Português" if ("por" in lang or "pob" in lang or "pt" in lang) else ("Inglês" if "eng" in lang else "Espanhol")
                            resultados.append({
                                "id": f"os_{idx}",
                                "idioma": label_lang,
                                "codigo": lang,
                                "nome": f"{label_lang} • OpenSubtitles #{idx + 1}",
                                "url": s.get("url", ""),
                            })
            except Exception:
                pass

    return {"legendas": resultados[:25], "imdb_id": imdb_id}


@app.get("/legendas/baixar")
async def baixar_legenda_vtt(url: str):
    from fastapi.responses import Response
    host = (urlparse(url).hostname or "").lower()
    dominios_permitidos = ("opensubtitles.org", "opensubtitles-v3.strem.io", "strem.io", "subs5.strem.io")
    if not any(host == d or host.endswith("." + d) for d in dominios_permitidos):
        raise HTTPException(status_code=400, detail="Domínio de legenda não permitido.")
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        r = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200:
            return Response(content="WEBVTT\n\n", media_type="text/vtt")
        try:
            texto = r.content.decode("utf-8")
        except UnicodeDecodeError:
            texto = r.content.decode("latin-1", errors="replace")

        # Converte SRT para WEBVTT caso nao comece com WEBVTT
        texto = texto.replace("\r\n", "\n").strip()
        if not texto.startswith("WEBVTT"):
            texto = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", texto)
            texto = "WEBVTT\n\n" + texto

        return Response(content=texto, media_type="text/vtt; charset=utf-8")


class _AquecerCdnLoteReq(_TBBaseModel):
    magnets: list[str] = []


@app.post("/aquecer-cdn-lote", dependencies=[Depends(verificar_app_secret)])
async def aquecer_cdn_lote(req: _AquecerCdnLoteReq, background_tasks: BackgroundTasks):
    vistos = set()
    unicos = []
    for m in req.magnets:
        raw = (m or "").strip()
        if not raw.lower().startswith("magnet:?xt=urn:btih:"):
            continue
        m_hash = re.search(r"btih:([a-zA-Z0-9]+)", raw, re.I)
        chave = m_hash.group(1).lower() if m_hash else raw.lower()
        if chave not in vistos:
            vistos.add(chave)
            unicos.append(raw)

    async def _aquecer_bg(lista_magnets: list[str]):
        for mag in lista_magnets:
            try:
                await stream_torbox(_TorBoxRequest(magnet=mag))
            except Exception:
                pass

    if unicos:
        background_tasks.add_task(_aquecer_bg, unicos)
    return {"ok": True, "enfileirados": len(unicos), "duplicados_ignorados": len(req.magnets) - len(unicos)}


# ==========================================
# PROXY TMDB PROTEGIDO (SEM EXPOR KEY NO APK)
# ==========================================
@app.get("/tmdb/search/{media_type}")
async def tmdb_search_proxy(media_type: str, q: str = ""):
    if media_type not in ("movie", "tv") or len(q.strip()) < 2:
        return {"results": []}
    tmdb_key = (os.getenv("TMDB_API_KEY") or os.getenv("TMDB_KEY") or "").strip()
    if not tmdb_key:
        return {"results": []}
    async with httpx.AsyncClient(timeout=8.0) as client:
        r = await client.get(
            f"https://api.themoviedb.org/3/search/{media_type}",
            params={"api_key": tmdb_key, "language": "pt-BR", "query": q.strip()},
        )
        return r.json() if r.status_code == 200 else {"results": []}

@app.get("/tmdb/details/{media_type}/{tmdb_id}")
async def tmdb_details_proxy(media_type: str, tmdb_id: int):
    if media_type not in ("movie", "tv"):
        raise HTTPException(status_code=400, detail="media_type inválido")
    tmdb_key = (os.getenv("TMDB_API_KEY") or os.getenv("TMDB_KEY") or "").strip()
    if not tmdb_key:
        raise HTTPException(status_code=500, detail="TMDB_API_KEY não configurada no servidor")
    async with httpx.AsyncClient(timeout=8.0) as client:
        r = await client.get(
            f"https://api.themoviedb.org/3/{media_type}/{tmdb_id}",
            params={
                "api_key": tmdb_key,
                "language": "pt-BR",
                "append_to_response": "credits,external_ids",
            },
        )
        if r.status_code != 200:
            raise HTTPException(status_code=r.status_code, detail="Falha ao consultar TMDB")
        return r.json()


@app.get("/tmdb/season/{tmdb_id}/{temporada}", dependencies=[Depends(verificar_app_secret)])
async def tmdb_season_proxy(tmdb_id: int, temporada: int):
    tmdb_key = (os.getenv("TMDB_API_KEY") or os.getenv("TMDB_KEY") or "").strip()
    if not tmdb_key:
        raise HTTPException(status_code=500, detail="TMDB_API_KEY não configurada no servidor")
    async with httpx.AsyncClient(timeout=8.0) as client:
        r = await client.get(
            f"https://api.themoviedb.org/3/tv/{tmdb_id}/season/{temporada}",
            params={"api_key": tmdb_key, "language": "pt-BR"},
        )
        if r.status_code != 200:
            raise HTTPException(status_code=r.status_code, detail="Falha ao consultar temporada TMDB")
        return r.json()

_TRENDING_CACHE = {"exp": 0.0, "hoje": [], "semana": [], "mes": [], "itens": []}
_TMDB_GENEROS_PT = {
    28: "Ação", 12: "Aventura", 16: "Animação", 35: "Comédia", 80: "Crime",
    99: "Documentário", 18: "Drama", 10751: "Família", 14: "Fantasia",
    36: "História", 27: "Terror", 10402: "Música", 9648: "Mistério",
    10749: "Romance", 878: "Ficção Científica", 10770: "Cinema TV",
    53: "Suspense", 10752: "Guerra", 37: "Faroeste",
    10759: "Ação e Aventura", 10762: "Kids", 10763: "Notícias",
    10764: "Reality", 10765: "Ficção Científica e Fantasia", 10766: "Novela",
    10767: "Talk Show", 10768: "Guerra e Política",
}


async def _sincronizar_tendencias_supabase(itens: list) -> dict:
    # [BLINDADO - TENDENCIAS TMDB HOJE SEMANA AUTO EM BREVE]
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    if not sb_key or not itens:
        return {"inseridos": 0, "ignorados": 0}
    inseridos = 0
    ignorados = 0
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            colunas = await _obter_colunas_midia(client, SUPABASE_URL, sb_key)
            tids = [str(it["tmdb_id"]) for it in itens if it.get("tmdb_id")]
            existentes_ids = set()
            if tids:
                in_clause = ",".join(tids[:80])
                r_ex = await client.get(
                    f"{SUPABASE_URL}/rest/v1/catalogo_midia?select=tmdb_id,titulo&tmdb_id=in.({in_clause})&limit=500",
                    headers=sb_headers(sb_key),
                )
                if r_ex.status_code == 200 and isinstance(r_ex.json(), list):
                    for rw in r_ex.json():
                        if rw.get("tmdb_id"):
                            existentes_ids.add(int(rw["tmdb_id"]))

            for it in itens:
                tid = int(it.get("tmdb_id") or 0)
                tit = str(it.get("titulo") or "").strip()
                if not tid or not tit or tid in existentes_ids:
                    ignorados += 1
                    continue
                r_t = await client.get(
                    f"{SUPABASE_URL}/rest/v1/catalogo_midia?select=id&titulo=ilike.{urllib.parse.quote(tit)}&limit=1",
                    headers=sb_headers(sb_key),
                )
                if r_t.status_code == 200 and isinstance(r_t.json(), list) and r_t.json():
                    ignorados += 1
                    continue

                eh_serie = bool(it.get("is_serie"))
                tag_tr = "em breve, trending_hoje" if it.get("posicao_hoje", 999) < 999 else "em breve, trending_semana"
                payload_raw = {
                    "titulo": tit,
                    "serie_nome": tit if eh_serie else "",
                    "tmdb_id": tid,
                    "nota_imdb": float(it.get("nota_imdb") or 0.0),
                    "categoria": "Série" if eh_serie else "Filme",
                    "temporada": 1 if eh_serie else 0,
                    "episodio": 1 if eh_serie else 0,
                    "url_stream": "",
                    "formato": "em_breve",
                    "capa_url": str(it.get("capa_url") or ""),
                    "banner_url": str(it.get("banner_url") or ""),
                    "sinopse": str(it.get("sinopse") or ""),
                    "genero": str(it.get("genero") or ""),
                    "ano": str(it.get("ano") or ""),
                    "tags": tag_tr,
                    "aprovado": True,
                    "link_ativo": True,
                }
                payload = {k: v for k, v in payload_raw.items() if k in colunas}
                r_ins = await client.post(
                    f"{SUPABASE_URL}/rest/v1/catalogo_midia",
                    headers={**sb_headers(sb_key), "Prefer": "return=minimal"},
                    json=payload,
                )
                if r_ins.status_code in (200, 201, 204):
                    inseridos += 1
                    existentes_ids.add(tid)
                else:
                    ignorados += 1
    except Exception:
        pass
    return {"inseridos": inseridos, "ignorados": ignorados}


@app.get("/tmdb/trending")
async def tmdb_trending_proxy(forcar: bool = False):
    import time as _tr_time
    agora = _tr_time.time()
    if not forcar and _TRENDING_CACHE["exp"] > agora and (_TRENDING_CACHE["hoje"] or _TRENDING_CACHE["semana"]):
        return {
            "hoje": _TRENDING_CACHE["hoje"],
            "semana": _TRENDING_CACHE["semana"],
            "mes": _TRENDING_CACHE["mes"],
            "itens": _TRENDING_CACHE["itens"],
            "cache": True,
        }

    tmdb_key = (os.getenv("TMDB_API_KEY") or os.getenv("TMDB_KEY") or "").strip()
    if not tmdb_key:
        return {"hoje": [], "semana": [], "mes": [], "itens": [], "erro": "TMDB_API_KEY ausente"}

    hoje_ids = []
    semana_ids = []
    mes_ids = []
    itens_map = {}

    def _registrar_item(item: dict, media_type: str, pos_hoje: int = 999, pos_semana: int = 999):
        tid = item.get("id")
        if not tid:
            return
        mt = media_type or str(item.get("media_type") or "movie").lower()
        if mt not in ("movie", "tv"):
            return
        eh_serie = mt == "tv"
        titulo = str(item.get("title") or item.get("name") or item.get("original_title") or item.get("original_name") or "").strip()
        if not titulo:
            return
        poster = str(item.get("poster_path") or "").strip()
        backdrop = str(item.get("backdrop_path") or "").strip()
        data_l = str(item.get("release_date") or item.get("first_air_date") or "").strip()
        gids = item.get("genre_ids") or []
        generos = ", ".join([_TMDB_GENEROS_PT[g] for g in gids if g in _TMDB_GENEROS_PT][:3])
        nota = round(float(item.get("vote_average") or 0.0), 1)
        prev = itens_map.get(tid)
        if prev:
            prev["posicao_hoje"] = min(prev["posicao_hoje"], pos_hoje)
            prev["posicao_semana"] = min(prev["posicao_semana"], pos_semana)
            return
        itens_map[tid] = {
            "tmdb_id": int(tid),
            "titulo": titulo,
            "categoria": "Série" if eh_serie else "Filme",
            "is_serie": eh_serie,
            "capa_url": f"https://image.tmdb.org/t/p/w500{poster}" if poster else "",
            "banner_url": f"https://image.tmdb.org/t/p/w1280{backdrop}" if backdrop else "",
            "sinopse": str(item.get("overview") or "").strip(),
            "genero": generos,
            "ano": data_l[:4] if len(data_l) >= 4 else "",
            "nota_imdb": nota,
            "posicao_hoje": pos_hoje,
            "posicao_semana": pos_semana,
        }

    async with httpx.AsyncClient(timeout=12.0) as client:
        for endpoint in ("movie", "tv"):
            pos = 0
            for pg in (1, 2):
                try:
                    r = await client.get(
                        f"https://api.themoviedb.org/3/trending/{endpoint}/day",
                        params={"api_key": tmdb_key, "language": "pt-BR", "page": pg},
                    )
                    if r.status_code == 200:
                        for item in (r.json().get("results") or []):
                            tid = item.get("id")
                            if tid:
                                pos += 1
                                if tid not in hoje_ids:
                                    hoje_ids.append(tid)
                                _registrar_item(item, endpoint, pos_hoje=pos)
                except Exception:
                    pass

        for endpoint in ("movie", "tv"):
            pos = 0
            for pg in (1, 2):
                try:
                    r = await client.get(
                        f"https://api.themoviedb.org/3/trending/{endpoint}/week",
                        params={"api_key": tmdb_key, "language": "pt-BR", "page": pg},
                    )
                    if r.status_code == 200:
                        for item in (r.json().get("results") or []):
                            tid = item.get("id")
                            if tid:
                                pos += 1
                                if tid not in semana_ids:
                                    semana_ids.append(tid)
                                _registrar_item(item, endpoint, pos_semana=pos)
                except Exception:
                    pass

        for endpoint in ("movie", "tv"):
            for pg in (1, 2):
                try:
                    r = await client.get(
                        f"https://api.themoviedb.org/3/{endpoint}/popular",
                        params={"api_key": tmdb_key, "language": "pt-BR", "page": pg},
                    )
                    if r.status_code == 200:
                        for item in (r.json().get("results") or []):
                            tid = item.get("id")
                            if tid and tid not in mes_ids:
                                mes_ids.append(tid)
                except Exception:
                    pass

    itens_ordenados = sorted(
        itens_map.values(),
        key=lambda x: (x["posicao_hoje"], x["posicao_semana"], -x["nota_imdb"]),
    )

    if hoje_ids or semana_ids or mes_ids:
        _TRENDING_CACHE["hoje"] = hoje_ids
        _TRENDING_CACHE["semana"] = semana_ids
        _TRENDING_CACHE["mes"] = mes_ids
        _TRENDING_CACHE["itens"] = itens_ordenados
        _TRENDING_CACHE["exp"] = agora + (6 * 3600)
        try:
            _tb_asyncio.create_task(_sincronizar_tendencias_supabase(itens_ordenados))
        except Exception:
            pass

    return {
        "hoje": hoje_ids,
        "semana": semana_ids,
        "mes": mes_ids,
        "itens": itens_ordenados,
        "cache": False,
    }


@app.get("/tmdb/sync-tendencias")
async def tmdb_sync_tendencias():
    dados = await tmdb_trending_proxy(forcar=True)
    res_sync = await _sincronizar_tendencias_supabase(dados.get("itens") or [])
    return {
        "ok": True,
        "total_hoje": len(dados.get("hoje") or []),
        "total_semana": len(dados.get("semana") or []),
        "total_itens": len(dados.get("itens") or []),
        "supabase_sync": res_sync,
    }


# ==============================================================================
# ROTAS DE PLATAFORMAS TMDB BR E SINCRONIZACAO DE NOTAS IMDB
# ==============================================================================
_PROVIDER_CACHE: dict[str, dict] = {}

PLATAFORMAS_TMDB = {
    "netflix": {"providers": "8", "networks": "213"},
    "prime video": {"providers": "119", "networks": "1024"},
    "hbo max": {"providers": "1899|384", "networks": "49|3186"},
    "disney+": {"providers": "337", "networks": "2739"},
    "espn": {"providers": "", "networks": "29"},
    "telecine": {"providers": "227|683|307", "networks": ""},
}


@app.get("/tmdb/provider-ids")
async def tmdb_provider_ids(plataforma: str):
    chave = plataforma.strip().lower()
    cfg = PLATAFORMAS_TMDB.get(chave)
    if not cfg:
        return {"tmdb_ids": [], "titulos": []}

    agora = _tb_time.time()
    cached = _PROVIDER_CACHE.get(chave)
    if cached and cached["exp"] > agora:
        return {"tmdb_ids": cached["ids"], "titulos": cached["titulos"], "cache": True}

    tmdb_key = (os.getenv("TMDB_API_KEY") or os.getenv("TMDB_KEY") or "").strip()
    if not tmdb_key:
        return {"tmdb_ids": [], "titulos": []}

    ids_encontrados = set()
    titulos_encontrados = set()

    async def _fetch(client, url, params):
        try:
            r = await client.get(url, params=params)
            if r.status_code == 200:
                return r.json().get("results") or []
        except Exception:
            pass
        return []

    async with httpx.AsyncClient(timeout=10.0) as client:
        tasks = []
        for media_type in ("movie", "tv"):
            for pg in range(1, 6):
                params = {
                    "api_key": tmdb_key,
                    "language": "pt-BR",
                    "watch_region": "BR",
                    "sort_by": "popularity.desc",
                    "page": pg,
                }
                if cfg["providers"]:
                    params["with_watch_providers"] = cfg["providers"]
                elif media_type == "tv" and cfg["networks"]:
                    params["with_networks"] = cfg["networks"]
                else:
                    continue
                tasks.append(_fetch(client, f"https://api.themoviedb.org/3/discover/{media_type}", params))

        if cfg["networks"]:
            for pg in range(1, 5):
                tasks.append(_fetch(client, "https://api.themoviedb.org/3/discover/tv", {
                    "api_key": tmdb_key,
                    "language": "pt-BR",
                    "with_networks": cfg["networks"],
                    "sort_by": "popularity.desc",
                    "page": pg,
                }))

        lotes = await _tb_asyncio.gather(*tasks, return_exceptions=True)
        for lote in lotes:
            if not isinstance(lote, list):
                continue
            for item in lote:
                tid = item.get("id")
                if tid:
                    ids_encontrados.add(int(tid))
                t = (item.get("title") or item.get("name") or "").strip().lower()
                if t:
                    titulos_encontrados.add(t)

    res_ids = list(ids_encontrados)
    res_tits = list(titulos_encontrados)
    if res_ids:
        _PROVIDER_CACHE[chave] = {
            "ids": res_ids,
            "titulos": res_tits,
            "exp": agora + (12 * 3600),
        }
    return {"tmdb_ids": res_ids, "titulos": res_tits, "cache": False}


@app.post("/catalog/sync-notas")
async def sync_notas_imdb_lote(background_tasks: BackgroundTasks, limite: int = 250):
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    tmdb_key = (os.getenv("TMDB_API_KEY") or os.getenv("TMDB_KEY") or "").strip()
    if not sb_key or not tmdb_key:
        raise HTTPException(status_code=500, detail="Chaves SUPABASE_SERVICE_KEY ou TMDB_API_KEY ausentes.")

    async def _worker_sync():
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            r = await client.get(
                f"{SUPABASE_URL}/rest/v1/catalogo_midia?select=id,tmdb_id,titulo,categoria,nota_imdb&or=(nota_imdb.is.null,nota_imdb.lte.0)&categoria=neq.TV%20Ao%20Vivo&limit={limite}",
                headers=sb_headers(sb_key),
            )
            if r.status_code != 200:
                return
            rows = r.json() or []
            cache_local = {}
            for row in rows:
                tit = (row.get("titulo") or "").strip()
                cat = (row.get("categoria") or "Filme").strip()
                tid = row.get("tmdb_id")
                chave = f"{tid or tit.lower()}"
                nota = cache_local.get(chave)

                if nota is None:
                    if tid:
                        mtype = "tv" if ("série" in cat.lower() or "serie" in cat.lower() or "anime" in cat.lower()) else "movie"
                        rt = await client.get(f"https://api.themoviedb.org/3/{mtype}/{tid}", params={"api_key": tmdb_key})
                        if rt.status_code == 200:
                            v = rt.json().get("vote_average")
                            if v and float(v) > 0:
                                nota = round(float(v), 1)
                    if not nota and tit:
                        meta = await enriquecer_tmdb_e_imdb(client, tit, cat, tmdb_key)
                        nota = meta.get("nota_imdb")
                        if not tid and meta.get("tmdb_id"):
                            tid = meta.get("tmdb_id")
                    cache_local[chave] = nota or 0.0

                if nota and nota > 0:
                    patch_body = {"nota_imdb": nota}
                    if tid and not row.get("tmdb_id"):
                        patch_body["tmdb_id"] = tid
                    await client.patch(
                        f"{SUPABASE_URL}/rest/v1/catalogo_midia?id=eq.{row['id']}",
                        headers=sb_headers(sb_key),
                        json=patch_body,
                    )

    background_tasks.add_task(_worker_sync)
    return {"ok": True, "mensagem": f"Sincronização de notas IMDb iniciada em segundo plano (até {limite} obras)."}


# ==============================================================================
# 1. WORKER AUTOMATICO DE PEDIDOS (pedidos_catalogo -> RoboScrap)
# ==============================================================================
_STATUS_PEDIDOS = {"rodando": False, "processados": 0, "atendidos": 0, "em_busca": 0, "mensagem": "Aguardando."}

@app.get("/pedidos/status")
async def status_pedidos():
    return _STATUS_PEDIDOS

@app.post("/pedidos/processar")
async def processar_pedidos_pendentes(background_tasks: BackgroundTasks, limite: int = 30):
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    tmdb_key = (os.getenv("TMDB_API_KEY") or os.getenv("TMDB_KEY") or "").strip()
    if not sb_key:
        raise HTTPException(status_code=500, detail="SUPABASE_SERVICE_KEY ausente.")
    if _STATUS_PEDIDOS.get("rodando"):
        return {"ok": True, "mensagem": "Processamento de pedidos já está em andamento.", "status": _STATUS_PEDIDOS}

    async def _worker_pedidos():
        global _STATUS_PEDIDOS
        _STATUS_PEDIDOS = {"rodando": True, "processados": 0, "atendidos": 0, "em_busca": 0, "mensagem": "Lendo pedidos pendentes..."}
        try:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                r = await client.get(
                    f"{SUPABASE_URL}/rest/v1/pedidos_catalogo?select=id,titulo,tipo,observacao,status&status=eq.pendente&order=criado_em.asc&limit={limite}",
                    headers=sb_headers(sb_key),
                )
                if r.status_code != 200:
                    _STATUS_PEDIDOS["mensagem"] = f"Erro ao ler pedidos_catalogo (HTTP {r.status_code})."
                    return
                pedidos = r.json() or []
                for ped in pedidos:
                    pid = ped.get("id")
                    tit = (ped.get("titulo") or "").strip()
                    tipo = (ped.get("tipo") or "Filme").strip()
                    if not pid or not tit:
                        continue

                    enc = urllib.parse.quote(tit)
                    chk = await client.get(
                        f"{SUPABASE_URL}/rest/v1/catalogo_midia?select=id,titulo&titulo=ilike.*{enc}*&limit=1",
                        headers=sb_headers(sb_key),
                    )
                    ja_existe = chk.status_code == 200 and bool(chk.json())

                    if ja_existe:
                        novo_status = "atendido"
                        obs = "Já disponível no catálogo CineMAX."
                        _STATUS_PEDIDOS["atendidos"] += 1
                    else:
                        meta = await enriquecer_tmdb_e_imdb(client, tit, tipo, tmdb_key) if tmdb_key else {}
                        match_m3u = next((i for i in INDICE_M3U if tit.lower() in (i.get("titulo") or "").lower()), None)
                        if match_m3u and not url_morta(match_m3u.get("url_stream", "")):
                            payload = {
                                "tmdb_id": meta.get("tmdb_id"),
                                "titulo": meta.get("titulo") or tit,
                                "categoria": "Série" if meta.get("media_type") == "tv" else "Filme",
                                "url_stream": match_m3u["url_stream"],
                                "formato": match_m3u.get("formato", "mp4"),
                                "capa_url": meta.get("capa_url") or match_m3u.get("capa_url", ""),
                                "banner_url": meta.get("banner_url", ""),
                                "sinopse": meta.get("sinopse", ""),
                                "genero": meta.get("genero") or "Ação, Aventura",
                                "ano": meta.get("ano") or None,
                                "nota_imdb": meta.get("nota_imdb"),
                                "aprovado": True,
                                "link_ativo": True,
                            }
                            await client.post(f"{SUPABASE_URL}/rest/v1/catalogo_midia", headers=sb_headers(sb_key), json=payload)
                            novo_status = "atendido"
                            obs = f"Adicionado automaticamente via M3U (TMDB {meta.get('tmdb_id') or '-'})."
                            _STATUS_PEDIDOS["atendidos"] += 1
                        else:
                            novo_status = "em_busca"
                            obs = f"TMDB: {meta.get('tmdb_id') or 'N/A'} | Nota: {meta.get('nota_imdb') or '-'} | Aguardando fonte."
                            _STATUS_PEDIDOS["em_busca"] += 1

                    await client.patch(
                        f"{SUPABASE_URL}/rest/v1/pedidos_catalogo?id=eq.{pid}",
                        headers=sb_headers(sb_key),
                        json={"status": novo_status, "observacao": obs},
                    )
                    _STATUS_PEDIDOS["processados"] += 1

                _STATUS_PEDIDOS["mensagem"] = f"Concluído: {_STATUS_PEDIDOS['atendidos']} atendidos, {_STATUS_PEDIDOS['em_busca']} em busca."
        except Exception as e:
            _STATUS_PEDIDOS["mensagem"] = f"Erro: {e}"
        finally:
            _STATUS_PEDIDOS["rodando"] = False

    background_tasks.add_task(_worker_pedidos)
    return {"ok": True, "mensagem": f"Processamento de até {limite} pedidos iniciado no RoboScrap!"}


# ==============================================================================
# 2. SINCRONIZACAO EM MASSA DE NOTAS IMDB (PARALELA E CONTROLADA)
# ==============================================================================
_STATUS_SYNC_NOTAS = {"rodando": False, "lidos": 0, "atualizados": 0, "mensagem": "Aguardando."}

@app.get("/catalog/sync-notas-status")
async def sync_notas_status():
    return _STATUS_SYNC_NOTAS

@app.post("/catalog/sync-notas-massa")
async def sync_notas_massa(background_tasks: BackgroundTasks, limite: int = 1500):
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    tmdb_key = (os.getenv("TMDB_API_KEY") or os.getenv("TMDB_KEY") or "").strip()
    if not sb_key or not tmdb_key:
        raise HTTPException(status_code=500, detail="Chaves SUPABASE_SERVICE_KEY ou TMDB_API_KEY ausentes.")
    if _STATUS_SYNC_NOTAS.get("rodando"):
        return {"ok": True, "mensagem": "Sincronização em massa já está rodando.", "status": _STATUS_SYNC_NOTAS}

    async def _worker_massa():
        global _STATUS_SYNC_NOTAS
        _STATUS_SYNC_NOTAS = {"rodando": True, "lidos": 0, "atualizados": 0, "mensagem": "Buscando obras sem nota no Supabase..."}
        sem = _tb_asyncio.Semaphore(5)
        cache_local = {}
        try:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                rows = []
                for off in range(0, limite, 500):
                    take = min(500, limite - off)
                    r = await client.get(
                        f"{SUPABASE_URL}/rest/v1/catalogo_midia?select=id,tmdb_id,titulo,categoria,nota_imdb&or=(nota_imdb.is.null,nota_imdb.lte.0)&categoria=neq.TV%20Ao%20Vivo&limit={take}&offset={off}",
                        headers=sb_headers(sb_key),
                    )
                    if r.status_code not in (200, 206):
                        break
                    lote = r.json() or []
                    rows.extend(lote)
                    if len(lote) < take:
                        break

                _STATUS_SYNC_NOTAS["lidos"] = len(rows)
                _STATUS_SYNC_NOTAS["mensagem"] = f"Enriquecendo {len(rows)} obras com notas IMDb/TMDB..."

                async def _proc_row(row):
                    async with sem:
                        tit = (row.get("titulo") or "").strip()
                        cat = (row.get("categoria") or "Filme").strip()
                        tid = row.get("tmdb_id")
                        chave = f"{tid or tit.lower()}"
                        nota = cache_local.get(chave)
                        if nota is None:
                            if tid:
                                mtype = "tv" if ("série" in cat.lower() or "serie" in cat.lower() or "anime" in cat.lower()) else "movie"
                                try:
                                    rt = await client.get(f"https://api.themoviedb.org/3/{mtype}/{tid}", params={"api_key": tmdb_key})
                                    if rt.status_code == 200:
                                        v = rt.json().get("vote_average")
                                        if v and float(v) > 0:
                                            nota = round(float(v), 1)
                                except Exception:
                                    pass
                            if not nota and tit:
                                meta = await enriquecer_tmdb_e_imdb(client, tit, cat, tmdb_key)
                                nota = meta.get("nota_imdb")
                                if not tid and meta.get("tmdb_id"):
                                    tid = meta.get("tmdb_id")
                            cache_local[chave] = nota or 0.0

                        if nota and nota > 0:
                            patch_body = {"nota_imdb": nota}
                            if tid and not row.get("tmdb_id"):
                                patch_body["tmdb_id"] = tid
                            try:
                                rp = await client.patch(
                                    f"{SUPABASE_URL}/rest/v1/catalogo_midia?id=eq.{row['id']}",
                                    headers=sb_headers(sb_key),
                                    json=patch_body,
                                )
                                if rp.status_code in (200, 204):
                                    _STATUS_SYNC_NOTAS["atualizados"] += 1
                            except Exception:
                                pass

                for i in range(0, len(rows), 50):
                    await _tb_asyncio.gather(*[_proc_row(rw) for rw in rows[i:i+50]], return_exceptions=True)

                _STATUS_SYNC_NOTAS["mensagem"] = f"Finalizado! {_STATUS_SYNC_NOTAS['atualizados']}/{len(rows)} obras atualizadas com nota real."
        except Exception as e:
            _STATUS_SYNC_NOTAS["mensagem"] = f"Erro: {e}"
        finally:
            _STATUS_SYNC_NOTAS["rodando"] = False

    background_tasks.add_task(_worker_massa)
    return {"ok": True, "mensagem": f"Sincronização em massa iniciada para até {limite} obras!"}


# ==============================================================================
# 3. GESTAO AUTOMATICA DE LINKS QUEBRADOS (APP -> ROBOSCRAP -> SUPABASE)
# ==============================================================================
class _LinkQuebradoReq(BaseModel):
    fonte_id: str = ""
    url_stream: str = ""
    titulo: str = ""
    erro: str = ""

@app.post("/catalog/reportar-quebrado")
async def reportar_link_quebrado(req: _LinkQuebradoReq):
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    if not sb_key:
        raise HTTPException(status_code=500, detail="SUPABASE_SERVICE_KEY ausente.")
    if not req.fonte_id and not req.url_stream:
        return {"ok": False, "mensagem": "fonte_id ou url_stream obrigatorio."}

    async with httpx.AsyncClient(timeout=10.0) as client:
        filtro = f"id=eq.{urllib.parse.quote(req.fonte_id)}" if req.fonte_id else f"url_stream=eq.{urllib.parse.quote(req.url_stream)}"
        r = await client.patch(
            f"{SUPABASE_URL}/rest/v1/catalogo_midia?{filtro}",
            headers=sb_headers(sb_key),
            json={"link_ativo": False},
        )
        return {"ok": r.status_code in (200, 204), "desativado": req.titulo or req.fonte_id}

@app.get("/catalog/links-quebrados")
async def listar_links_quebrados(limite: int = 100):
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    if not sb_key:
        raise HTTPException(status_code=500, detail="SUPABASE_SERVICE_KEY ausente.")
    async with httpx.AsyncClient(timeout=12.0) as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/catalogo_midia?select=id,titulo,categoria,url_stream,formato,criado_em&link_ativo=eq.false&order=criado_em.desc&limit={limite}",
            headers=sb_headers(sb_key),
        )
        itens = r.json() if r.status_code == 200 else []
        return {"total": len(itens), "itens": itens}


# ==============================================================================
# 4. LIMPEZA DE ADULTOS + JOGOS REAIS (CRUZAMENTO ESPN + FUTEBOLNATV)
# ==============================================================================
@app.post("/catalog/limpar-adultos")
async def limpar_adultos_catalogo():
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    if not sb_key:
        raise HTTPException(status_code=500, detail="SUPABASE_SERVICE_KEY ausente.")
    desativados = 0
    async with httpx.AsyncClient(timeout=20.0) as client:
        for off in range(0, 10000, 1000):
            r = await client.get(
                f"{SUPABASE_URL}/rest/v1/catalogo_midia?select=id,titulo,categoria,genero,url_stream&link_ativo=eq.true&limit=1000&offset={off}",
                headers=sb_headers(sb_key),
            )
            if r.status_code not in (200, 206):
                break
            rows = r.json() or []
            if not rows:
                break
            for row in rows:
                if eh_conteudo_adulto(str(row.get("titulo") or ""), f"{row.get('categoria') or ''} {row.get('genero') or ''}", str(row.get("url_stream") or "")):
                    await client.patch(
                        f"{SUPABASE_URL}/rest/v1/catalogo_midia?id=eq.{row['id']}",
                        headers=sb_headers(sb_key),
                        json={"link_ativo": False, "aprovado": False},
                    )
                    desativados += 1
            if len(rows) < 1000:
                break
    return {"ok": True, "adultos_removidos": desativados}

_SPORTS_CACHE = {"exp": 0.0, "jogos": []}
_TABELAS_CACHE = {}

@app.get("/sports/tabelas")
async def sports_tabelas(liga: str = "bra.1"):
    lg = re.sub(r"[^a-z0-9\.]", "", (liga or "bra.1").lower()) or "bra.1"
    ag = _tb_time.time()
    c = _TABELAS_CACHE.get(lg)
    if c and c["exp"] > ag and c["linhas"]:
        return {"liga": lg, "linhas": c["linhas"], "cache": True}
    linhas = []
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as cl:
            r = await cl.get(f"https://site.api.espn.com/apis/v2/sports/soccer/{lg}/standings")
            if r.status_code == 200:
                d = r.json() or {}
                grupos = d.get("children") or [d]
                for g in grupos:
                    gn = str(g.get("name") or "")
                    ents = ((g.get("standings") or {}).get("entries")) or []
                    for idx, e in enumerate(ents, 1):
                        tm = e.get("team") or {}
                        st = {x.get("name"): x.get("value") for x in (e.get("stats") or []) if isinstance(x, dict)}
                        lg0 = ((tm.get("logos") or [{}])[0]).get("href") or ""
                        linhas.append({
                            "pos": int(st.get("rank") or idx),
                            "time": str(tm.get("shortDisplayName") or tm.get("displayName") or ""),
                            "escudo": str(lg0),
                            "pts": int(st.get("points") or 0),
                            "j": int(st.get("gamesPlayed") or 0),
                            "v": int(st.get("wins") or 0),
                            "e": int(st.get("ties") or 0),
                            "d": int(st.get("losses") or 0),
                            "sg": int(st.get("pointDifferential") or 0),
                            "grupo": gn if len(grupos) > 1 else "",
                        })
    except Exception:
        pass
    if linhas:
        _TABELAS_CACHE[lg] = {"exp": ag + 1800, "linhas": linhas}
    return {"liga": lg, "linhas": linhas, "cache": False}
_EPG_SPORTS_CACHE = {"exp": 0.0, "canais": []}

_LIGAS_ESPN = [
    ("soccer", "bra.1", "Brasileirão Série A", 100),
    ("soccer", "conmebol.libertadores", "Libertadores", 98),
    ("soccer", "bra.copa_do_brasil", "Copa do Brasil", 96),
    ("soccer", "uefa.champions", "Champions League", 95),
    ("soccer", "conmebol.sudamericana", "Sul-Americana", 90),
    ("soccer", "eng.1", "Premier League", 88),
    ("soccer", "esp.1", "La Liga", 86),
    ("soccer", "ita.1", "Serie A Itália", 84),
    ("soccer", "ger.1", "Bundesliga", 82),
    ("soccer", "fra.1", "Ligue 1", 80),
    ("basketball", "nba", "NBA", 87),
]
_BLOQUEAR_ESPORTE = (
    "sub-20", "sub 20", "sub20", "u-20", "u20", "sub-17", "sub 17", "sub-23",
    "série b", "serie b", "série c", "serie c", "série d", "serie d",
    "2ª divisão", "segunda divisão", "segunda divisao", "championship", "2. bundesliga",
)
_EMISSORAS_US = ("espn+", "paramount+", "peacock", "cbs", "nbc", "usa net", "fox deportes", "tudn", "fubo", "beIN")

def _norm_esporte(s: str) -> str:
    s = (s or "").lower()
    for a, b in (("á","a"),("à","a"),("â","a"),("ã","a"),("é","e"),("ê","e"),("í","i"),("ó","o"),("ô","o"),("õ","o"),("ú","u"),("ç","c")):
        s = s.replace(a, b)
    return re.sub(r"[^a-z0-9\s]", " ", s).strip()

def _eh_jogo_bloqueado(texto: str) -> bool:
    low = (texto or "").lower()
    return any(b in low for b in _BLOQUEAR_ESPORTE)

async def _buscar_canais_futebolnatv(client: httpx.AsyncClient) -> list:
    canais_br = tuple(f"Premiere {i}" for i in range(8,1,-1)) + ("Premiere","SporTV 3","SporTV 2","SporTV","ESPN 4","ESPN 3","ESPN 2","ESPN","Prime Video","BandSports","Nosso Futebol","HBO Max","CazéTV","CazeTV","TV Brasil","Disney+","Combate","YouTube","Record","Globo","Space","Band","DAZN","Goat","TNT","SBT","Max")
    extraidos = []
    try:
        r = await client.get("https://mantosdofutebol.com.br/guia-de-jogos-tv-hoje-ao-vivo/", headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code == 200 and len(r.text) > 500:
            blocos = re.split(r"(?=\b\d{2}h\d{2}\b)", re.sub(r"<[^>]+>", " ", r.text))
            for bl in blocos[1:90]:
                txt = re.sub(r"\s+", " ", bl).strip()
                if not txt or _eh_jogo_bloqueado(txt): continue
                tl, achados = txt.lower(), []
                for c in canais_br:
                    cl = c.lower()
                    if re.search(r"(?<![a-z0-9])" + re.escape(cl) + r"(?![a-z0-9])", tl) and not any(cl in a.lower() for a in achados): achados.append(c)
                if achados: extraidos.append({"texto_norm": _norm_esporte(txt), "emissora": " / ".join(dict.fromkeys(achados[:2]))})
    except Exception: pass
    return extraidos

async def _buscar_epg_canais_esportivos(client: httpx.AsyncClient, forcar: bool = False) -> list:
    # [BLINDADO - EPG DIA TODO RIGOROSO]
    import base64 as _b64
    from datetime import datetime, timezone
    agora = _tb_time.time()
    if not forcar and _EPG_SPORTS_CACHE["exp"] > agora and _EPG_SPORTS_CACHE["canais"]:
        return _EPG_SPORTS_CACHE["canais"]
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    if not sb_key:
        return []
    try:
        filtro_or = ",".join([
            "titulo.ilike.*caze*", "titulo.ilike.*disney*", "titulo.ilike.*espn*",
            "titulo.ilike.*sportv*", "titulo.ilike.*premiere*", "titulo.ilike.*tnt*",
            "titulo.ilike.*band*sport*", "titulo.ilike.*combate*", "titulo.ilike.*paramount*",
            "titulo.ilike.*globo*", "titulo.ilike.*nosso*futebol*", "titulo.ilike.*nsports*",
            "titulo.ilike.*dazn*", "titulo.ilike.*sbt*", "titulo.ilike.*record*",
            "titulo.ilike.*max*", "titulo.ilike.*prime*",
        ])
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/catalogo_midia?select=titulo,url_stream&link_ativo=eq.true&categoria=ilike.*tv*&or=({filtro_or})&limit=80",
            headers=sb_headers(sb_key),
            timeout=10.0,
        )
        rows = (r.json() or []) if r.status_code == 200 else []
        import glob as _glb, sqlite3 as _sqe
        # [BLINDADO - EPG XTREAM STREAM ID POR M3U]
        try:
            _ru=await client.get(f"{SUPABASE_URL}/rest/v1/usuarios_acesso?ativo=eq.true&select=listas&limit=5",headers=sb_headers(sb_key),timeout=6.0)
            if _ru.status_code==200:
                _va=set()
                for _u in (_ru.json() or []):
                    for _l in (_u.get("listas") or []):
                        _um=str((_l or {}).get("url") or "").strip() if isinstance(_l,dict) else ""
                        if not _um: continue
                        _pu=urlparse(_um);_qs=urllib.parse.parse_qs(_pu.query);_un=(_qs.get("username") or [""])[0];_pw=(_qs.get("password") or [""])[0]
                        if _pu.netloc and _un and _pw and (_pu.netloc,_un) not in _va:
                            _va.add((_pu.netloc,_un))
                            try:
                                _rls=await client.get(f"{_pu.scheme}://{_pu.netloc}/player_api.php?username={urllib.parse.quote(_un)}&password={urllib.parse.quote(_pw)}&action=get_live_streams",timeout=8.0)
                                if _rls.status_code==200:
                                    for _st in (_rls.json() or []):
                                        _nm=str(_st.get("name") or "");_sid=_st.get("stream_id")
                                        if _sid and any(k in _nm.lower() for k in ("espn","sportv","premiere","caze","cazé","tnt","combate","paramount","band","disney","prime")):
                                            rows.append({"titulo":_nm,"url_stream":f"{_pu.scheme}://{_pu.netloc}/live/{_un}/{_pw}/{_sid}.ts"})
                            except Exception: pass
        except Exception: pass
        for _dbp in _glb.glob("/tmp/usr_m3u_*.db")[:3]:
            try:
                _cn = _sqe.connect(_dbp)
                _qr = _cn.execute("SELECT titulo,url_stream FROM fontes WHERE categoria='TV Ao Vivo' AND (titulo_norm LIKE '%espn%' OR titulo_norm LIKE '%sportv%' OR titulo_norm LIKE '%premiere%' OR titulo_norm LIKE '%combate%' OR titulo_norm LIKE '%caze%' OR titulo_norm LIKE '%tnt%') LIMIT 60").fetchall()
                _cn.close()
                for _t,_u in _qr: rows.append({"titulo":_t,"url_stream":_u})
            except Exception: pass
    except Exception:
        return []

    sem = _tb_asyncio.Semaphore(12)

    def _dec(raw):
        s = str(raw or "").strip()
        if not s:
            return ""
        try:
            return _b64.b64decode(s).decode("utf-8", errors="ignore")
        except Exception:
            return s

    def _parse_ts(val_ts, val_str):
        try:
            n = int(str(val_ts or "").strip())
            if n > 1000000000:
                return n
        except Exception:
            pass
        s = str(val_str or "").strip()
        if s:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    dt = datetime.strptime(s[:19], fmt).replace(tzinfo=timezone.utc)
                    return int(dt.timestamp())
                except Exception:
                    pass
        return 0

    async def _fetch_epg(row):
        async with sem:
            tit = str(row.get("titulo") or "").strip()
            u_raw = str(row.get("url_stream") or "").strip()
            pu = urlparse(u_raw)
            segs = [x for x in pu.path.split("/") if x]
            user = pwd = sid = ""
            if len(segs) >= 4 and segs[0] in ("live", "movie"):
                user, pwd, sid = segs[1], segs[2], re.sub(r"\.[a-zA-Z0-9]+$", "", segs[3])
            elif len(segs) == 3:
                user, pwd, sid = segs[0], segs[1], re.sub(r"\.[a-zA-Z0-9]+$", "", segs[2])
            if not (pu.netloc and user and pwd and sid):
                return None
            base_api = f"{pu.scheme}://{pu.netloc}/player_api.php?username={urllib.parse.quote(user)}&password={urllib.parse.quote(pwd)}"
            listings = []
            for act in (f"get_simple_data_table&stream_id={sid}", f"get_short_epg&stream_id={sid}&limit=24"):
                try:
                    repg = await client.get(f"{base_api}&action={act}", timeout=5.0)
                    if repg.status_code == 200:
                        data = repg.json() or {}
                        cand = data.get("epg_listings") or []
                        if cand:
                            listings = cand
                            break
                except Exception:
                    pass
            if not listings:
                return None
            programas = []
            min_ts = int(agora) - 14400
            max_ts = int(agora) + 129600
            for it in listings:
                if not isinstance(it, dict):
                    continue
                st_ts = _parse_ts(it.get("start_timestamp"), it.get("start"))
                en_ts = _parse_ts(it.get("stop_timestamp"), it.get("end"))
                if st_ts > 0 and (st_ts < min_ts or st_ts > max_ts):
                    continue
                txt_p = _norm_esporte(_dec(it.get("title")) + " " + _dec(it.get("description")))
                if txt_p:
                    programas.append({"texto": txt_p, "start_ts": st_ts, "stop_ts": en_ts})
            if programas:
                return {"titulo": tit, "titulo_norm": _norm_esporte(tit), "programas": programas}
            return None

    res = await _tb_asyncio.gather(*[_fetch_epg(rw) for rw in rows[:100]], return_exceptions=True)
    validos = [x for x in res if isinstance(x, dict)]
    if validos:
        _EPG_SPORTS_CACHE["canais"] = validos
        _EPG_SPORTS_CACHE["exp"] = agora + 900
    return validos

async def _buscar_jogos_mantos(client):
    import html as _hm
    from datetime import datetime, timedelta, timezone
    cb=("CazéTV","CazeTV","GETV","Disney+","Globo","SporTV 3","SporTV 2","SporTV",)+tuple(f"Premiere {n}" for n in range(8,1,-1))+("Premiere","ESPN 4","ESPN 3","ESPN 2","ESPN","TNT","Space","HBO Max","Max","BandSports","Band","SBT","Record News","Record","TV Brasil","SportyNet","XSports","Prime Video","DAZN","Combate","Nosso Futebol","YouTube","Goat","NSports")
    out,ag=[],_tb_time.time()
    try:
        r=await client.get("https://mantosdofutebol.com.br/guia-de-jogos-tv-hoje-ao-vivo/",headers={"User-Agent":"Mozilla/5.0"})
        if r.status_code!=200 or len(r.text)<500: return []
        t=_hm.unescape(re.sub(r"<br\s*/?>|</p>|</div>|</li>|</h[1-6]>","\n",r.text,flags=re.I))
        t=re.sub(r"<[^>]+>"," ",t)
        brt=datetime.utcnow()-timedelta(hours=3)
        dc,mc=brt.day,brt.month
        lns=[re.sub(r"\s+"," ",l).strip() for l in t.splitlines() if l.strip()]
        i=0
        while i<len(lns):
            ln=lns[i]
            md=re.search(r"(?:Segunda|Terça|Terca|Quarta|Quinta|Sexta|Sábado|Sabado|Domingo)\s+[–\-]\s+(\d{2})/(\d{2})",ln,re.I)
            if md: dc,mc=int(md.group(1)),int(md.group(2)); i+=1; continue
            mj=re.match(r"^(\d{2})h(\d{2})\s+[–\-]\s+(.+?)\s+x\s+(.+?)\s+[–\-]\s+(.+)$",ln,re.I)
            if mj:
                hh,mm,ca,fo,cp=int(mj.group(1)),int(mj.group(2)),mj.group(3).strip(),mj.group(4).strip(),mj.group(5).strip()
                ct=lns[i+1].lower() if i+1<len(lns) and lns[i+1].lower().startswith("canais:") else ""
                if ct: i+=1
                ach=[]
                for c in cb:
                    if c.lower() in ct and not any(c.lower() in x.lower() for x in ach): ach.append("CazéTV" if c.lower()=="cazetv" else c)
                try:
                    dt=datetime(brt.year+(1 if mc==1 and brt.month==12 else 0),mc,dc,hh,mm,tzinfo=timezone.utc)+timedelta(hours=3)
                    diso,av=dt.strftime("%Y-%m-%dT%H:%M:%SZ"),(dt.timestamp()<=ag<=dt.timestamp()+6900)
                except Exception: diso,av="",False
                out.append({"timeCasa":ca,"timeFora":fo,"campeonato":cp,"emissora":" / ".join(ach[:3]),"date":diso,"aoVivo":av})
            i+=1
    except Exception: pass
    return out

_ESCUDOS_CACHE = {}

async def _buscar_escudo_time(client, nome: str) -> str:
    k = _norm_esporte(nome)
    if not k: return ""
    if k in _ESCUDOS_CACHE: return _ESCUDOS_CACHE[k]
    q = urllib.parse.quote(k)
    url = ""
    try:
        r = await client.get(f"https://www.thesportsdb.com/api/v1/json/3/searchteams.php?t={q}", timeout=3.5)
        if r.status_code == 200:
            tms = (r.json() or {}).get("teams") or []
            soc = next((t for t in tms if str(t.get("strSport") or "").lower() == "soccer"), tms[0] if tms else None)
            if soc: url = str(soc.get("strBadge") or soc.get("strTeamBadge") or "")
    except Exception: pass
    if not url:
        try:
            r2 = await client.get(f"https://site.web.api.espn.com/apis/common/v3/search?query={q}&type=team&limit=2", timeout=3.5)
            if r2.status_code == 200:
                its = (r2.json() or {}).get("items") or []
                if its:
                    imgs = its[0].get("images") or []
                    url = str((imgs[0].get("url") if imgs else "") or its[0].get("image") or "")
        except Exception: pass
    _ESCUDOS_CACHE[k] = url
    return url

@app.get("/sports/jogos-do-dia")
async def sports_jogos_do_dia(forcar: bool = False):
    from datetime import datetime, timedelta
    agora = _tb_time.time()
    if not forcar and _SPORTS_CACHE["exp"] > agora and _SPORTS_CACHE["jogos"]:
        return {"jogos": _SPORTS_CACHE["jogos"], "cache": True}

    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
        mantos_lista, fntv_lista, epg_canais = await _tb_asyncio.gather(
            _buscar_jogos_mantos(client),
            _buscar_canais_futebolnatv(client),
            _buscar_epg_canais_esportivos(client, forcar=forcar),
        )

        def _variantes_time(nome: str) -> list:
            n = _norm_esporte(nome)
            if not n:
                return []
            vars_set = [n]
            apelidos = {
                "athletico pr": ["athletico", "atletico paranaense", "cap"],
                "athletico paranaense": ["athletico", "athletico pr"],
                "atletico mg": ["atletico mineiro", "galo"],
                "atletico mineiro": ["atletico mg", "galo"],
                "atletico go": ["atletico goianiense"],
                "red bull bragantino": ["bragantino", "rb bragantino"],
                "rb bragantino": ["bragantino", "red bull bragantino"],
                "vasco da gama": ["vasco"],
                "botafogo rj": ["botafogo"],
                "flamengo rj": ["flamengo"],
                "fluminense rj": ["fluminense"],
                "sao paulo": ["sao paulo fc", "spfc"],
                "internacional": ["inter"],
                "paris saint germain": ["psg", "paris sg"],
                "manchester city": ["man city"],
                "manchester united": ["man united", "man utd"],
                "real madrid": ["r madrid"],
                "atletico madrid": ["atletico de madrid"],
                "inter milan": ["inter de milao", "internazionale"],
                "ac milan": ["milan"],
                "bayern munich": ["bayern de munique", "bayern"],
                "borussia dortmund": ["dortmund"],
            }
            for k, vs in apelidos.items():
                if k in n:
                    vars_set.extend(vs)
            sem_sufixo = re.sub(r"\b(fc|ec|sc|ac|cf|rj|sp|mg|rs|pr|ba|pe|ce|go|clube|club|esporte|futebol)\b", " ", n)
            sem_sufixo = re.sub(r"\s+", " ", sem_sufixo).strip()
            if len(sem_sufixo) >= 4 and sem_sufixo not in vars_set:
                vars_set.append(sem_sufixo)
            return [v for v in dict.fromkeys(vars_set) if len(v) >= 4]

        def _time_no_texto(variantes: list, texto: str) -> bool:
            for v in variantes:
                if re.search(r"(?:^|\s)" + re.escape(v) + r"(?:$|\s)", texto):
                    return True
                if len(v) >= 6 and v in texto:
                    return True
            return False

        def _parse_data_iso_ts(data_iso: str) -> int:
            s = (data_iso or "").strip()
            if not s:
                return 0
            try:
                from datetime import datetime, timezone
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return int(dt.timestamp())
            except Exception:
                return 0

        def _casar_emissora_fntv(casa: str, fora: str, emissora_atual: str) -> str:
            v1, v2 = _variantes_time(casa), _variantes_time(fora)
            for item in fntv_lista:
                t = item["texto_norm"]
                if _time_no_texto(v1, t) and _time_no_texto(v2, t):
                    return item["emissora"]
            low_em = (emissora_atual or "").lower()
            if any(us in low_em for us in _EMISSORAS_US):
                return ""
            return emissora_atual

        def _casar_canal_epg(casa: str, fora: str, data_iso: str = "", emissora_hint: str = "") -> str:
            v1, v2 = _variantes_time(casa), _variantes_time(fora)
            if not v1 or not v2:
                return ""
            jogo_ts = _parse_data_iso_ts(data_iso)
            em_norm = _norm_esporte(emissora_hint)
            em_tokens = [tok for tok in em_norm.split() if len(tok) >= 3 and tok not in ("tv", "hd", "fhd", "mais")]

            melhor_titulo = ""
            melhor_score = -1

            for c in epg_canais:
                progs = c.get("programas") or []
                tit_norm = c.get("titulo_norm") or _norm_esporte(c.get("titulo") or "")
                for pr in progs:
                    t = pr.get("texto") or ""
                    if not (_time_no_texto(v1, t) and _time_no_texto(v2, t)):
                        continue
                    st_ts = int(pr.get("start_ts") or 0)
                    en_ts = int(pr.get("stop_ts") or 0)
                    if jogo_ts > 0 and st_ts > 0:
                        diff_ini = abs(st_ts - jogo_ts)
                        dentro_bloco = (st_ts - 1800 <= jogo_ts <= en_ts) if en_ts > st_ts else False
                        if diff_ini > 5400 and not dentro_bloco:
                            continue
                    score = 100
                    if jogo_ts > 0 and st_ts > 0 and abs(st_ts - jogo_ts) <= 1800:
                        score += 25
                    if em_tokens and any(tok in tit_norm for tok in em_tokens):
                        score += 50
                    if "fhd" in tit_norm or "4k" in tit_norm or "1080" in tit_norm:
                        score += 15
                    elif "hd" in tit_norm:
                        score += 8
                    if score > melhor_score:
                        melhor_score = score
                        melhor_titulo = c["titulo"]
            return melhor_titulo

        async def _buscar_janela(dias: int):
            encontrados, vistos = [], set()
            hoje = datetime.utcnow()
            params_extra = {}
            if dias > 0:
                fim = hoje + timedelta(days=dias)
                params_extra["dates"] = f"{hoje.strftime('%Y%m%d')}-{fim.strftime('%Y%m%d')}"

            async def _fetch_liga(esporte, slug, nome_liga, prio):
                url = f"https://site.api.espn.com/apis/site/v2/sports/{esporte}/{slug}/scoreboard"
                try:
                    r = await client.get(url, params=params_extra)
                    if r.status_code != 200:
                        return []
                    out = []
                    for ev in (r.json().get("events") or []):
                        ev_name = str(ev.get("name") or "")
                        if _eh_jogo_bloqueado(f"{nome_liga} {ev_name}"):
                            continue
                        comps = ev.get("competitions") or []
                        if not comps:
                            continue
                        comp = comps[0]
                        competitors = comp.get("competitors") or []
                        if len(competitors) < 2:
                            continue
                        st = ev.get("status") or {}
                        state = str((st.get("type") or {}).get("state") or "pre").lower()
                        if state == "post":
                            continue
                        home = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
                        away = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])
                        ht, at = home.get("team") or {}, away.get("team") or {}
                        t_casa = str(ht.get("shortDisplayName") or ht.get("displayName") or "Time A")
                        t_fora = str(at.get("shortDisplayName") or at.get("displayName") or "Time B")
                        if _eh_jogo_bloqueado(f"{t_casa} {t_fora}"):
                            continue
                        ao_vivo = state == "in"
                        emissora = ""
                        bcasts = comp.get("broadcasts") or []
                        if bcasts and isinstance(bcasts[0], dict):
                            names = bcasts[0].get("names") or []
                            if names:
                                emissora = str(names[0])
                        emissora = _casar_emissora_fntv(t_casa, t_fora, emissora)
                        if not emissora:
                            _lg_map = {"champions": "TNT / Max", "libertadores": "ESPN / Globo", "sul-americana": "ESPN / SBT", "brasileirao": "Premiere / SporTV", "copa do brasil": "Premiere / SporTV", "premier": "ESPN / Disney+", "la liga": "ESPN / Disney+", "serie a": "ESPN / Disney+", "bundesliga": "SporTV / CazéTV", "ligue 1": "CazéTV", "nba": "ESPN / Prime Video"}
                            _nl = nome_liga.lower()
                            emissora = next((v for k, v in _lg_map.items() if k in _nl), "ESPN")
                        canal_epg = _casar_canal_epg(t_casa, t_fora, str(ev.get("date") or ""), emissora)
                        out.append({
                            "id": str(ev.get("id") or f"{slug}_{t_casa}_{t_fora}"),
                            "campeonato": nome_liga,
                            "timeCasa": t_casa,
                            "escudoCasa": str(ht.get("logo") or ""),
                            "placarCasa": str(home.get("score") or "0"),
                            "timeFora": t_fora,
                            "escudoFora": str(at.get("logo") or ""),
                            "placarFora": str(away.get("score") or "0"),
                            "aoVivo": ao_vivo,
                            "clock": str(st.get("displayClock") or ""),
                            "date": str(ev.get("date") or ""),
                            "emissora": emissora,
                            "canalExato": canal_epg,
                            "prioridade": prio + (600 if ao_vivo else 180) + (50 if canal_epg else (30 if emissora else 0)),
                        })
                    return out
                except Exception:
                    return []

            lotes = await _tb_asyncio.gather(*[_fetch_liga(*lg) for lg in _LIGAS_ESPN], return_exceptions=True)
            for lote in lotes:
                if not isinstance(lote, list):
                    continue
                for j in lote:
                    if j["id"] not in vistos:
                        vistos.add(j["id"])
                        encontrados.append(j)
            return encontrados

        ej=await _buscar_janela(0)
        if len(mantos_lista)<4 and len(ej)<6: ej=await _buscar_janela(14)
        us,fn=set(),[]
        for k,m in enumerate(mantos_lista):
            v1,v2=_variantes_time(m["timeCasa"]),_variantes_time(m["timeFora"])
            me=next((e for e in ej if e["id"] not in us and _time_no_texto(v1,_norm_esporte(e["timeCasa"]+" "+e["timeFora"])) and _time_no_texto(v2,_norm_esporte(e["timeCasa"]+" "+e["timeFora"]))),None)
            if me: us.add(me["id"])
            em=m["emissora"] or (me["emissora"] if me else "")
            di=me["date"] if me and me.get("date") else m["date"]
            av=me["aoVivo"] if me else m["aoVivo"]
            ce=_casar_canal_epg(m["timeCasa"],m["timeFora"],di,em)
            pb=140 if any(w in m["campeonato"].lower() for w in ("brasileir","copa do brasil","libertadores","champions","intercontinental","sul-americana","selecao","seleção")) else 120
            fn.append({"id":me["id"] if me else f"mantos_{k}","campeonato":m["campeonato"],"timeCasa":m["timeCasa"],"escudoCasa":me["escudoCasa"] if me else "","placarCasa":me["placarCasa"] if me else "0","timeFora":m["timeFora"],"escudoFora":me["escudoFora"] if me else "","placarFora":me["placarFora"] if me else "0","aoVivo":av,"clock":me["clock"] if me else "","date":di,"emissora":em,"canalExato":ce,"prioridade":pb+(600 if av else 220)+(50 if ce else (30 if em else 0))})
        vs={x["id"] for x in fn}
        for e in ej:
            if e["id"] in us or e["id"] in vs: continue
            vs.add(e["id"])
            if "nba" in e["campeonato"].lower(): e["prioridade"]=min(e["prioridade"],225 if not e["aoVivo"] else 665)
            fn.append(e)
        fn.sort(key=lambda x:(-x["prioridade"],x["date"]))
        top=fn[:24]
        falt_esc = {j[c] for j in top for c in ("timeCasa","timeFora") if not j.get("escudoCasa" if c=="timeCasa" else "escudoFora")}
        if falt_esc:
            sem_e = _tb_asyncio.Semaphore(8)
            async def _get_e(nm):
                async with sem_e: return nm, await _buscar_escudo_time(client, nm)
            mp_e = dict(await _tb_asyncio.gather(*[_get_e(nm) for nm in falt_esc]))
            for j in top:
                if not j.get("escudoCasa"): j["escudoCasa"] = mp_e.get(j["timeCasa"], "")
                if not j.get("escudoFora"): j["escudoFora"] = mp_e.get(j["timeFora"], "")

    if top:
        _SPORTS_CACHE["jogos"]=top
        _SPORTS_CACHE["exp"]=agora+600
    return {"jogos":top,"mantos_lidos":len(mantos_lista),"epg_lidos":len(epg_canais),"fntv_lidos":len(fntv_lista),"cache":False}


_SEM_ENRIQUECER = _tb_asyncio.Semaphore(4)
_COLUNAS_MIDIA_CACHE: set[str] | None = None

async def _obter_colunas_midia(client: httpx.AsyncClient, sb_url: str, sb_key: str) -> set[str]:
    global _COLUNAS_MIDIA_CACHE
    if _COLUNAS_MIDIA_CACHE:
        return _COLUNAS_MIDIA_CACHE
    try:
        r = await client.get(
            f"{sb_url}/rest/v1/catalogo_midia?select=*&limit=1",
            headers=sb_headers(sb_key),
            timeout=10.0,
        )
        if r.status_code == 200 and isinstance(r.json(), list) and r.json():
            _COLUNAS_MIDIA_CACHE = set(r.json()[0].keys())
            return _COLUNAS_MIDIA_CACHE
    except Exception:
        pass
    return {
        "titulo", "serie_nome", "tmdb_id", "nota_imdb", "categoria",
        "temporada", "episodio", "url_stream", "formato", "capa_url",
        "banner_url", "sinopse", "genero", "ano", "resolucao",
        "tipo_audio", "idiomas_audio", "aprovado", "link_ativo",
    }

# =====================================================================
# LISTAS M3U FIXAS + ENRIQUECIMENTO COMPLETO + LOTES + AGENDADOR DIARIO
# =====================================================================
import asyncio as _asyncio
import datetime as _dt
import re as _re

_sync_em_execucao = set()
_sync_pausadas = set()
_ultimo_disparo_dia = {}
_CACHE_META_FIXAS: dict[str, dict] = {}

_PLATAFORMAS_REGEX = _re.compile(
    r"^(NETFLIX|HBO|HBO MAX|MAX|AMAZON|PRIME VIDEO|AMAZON PRIME VIDEO|DISNEY|DISNEY\+|GLOBO|GLOBO PLAY|GLOBOPLAY|PARAMOUNT|PARAMOUNT\+|APPLE TV|APPLE TV\+|STAR\+|SERIES VARIADAS|FILMES VARIADOS|LANCAMENTOS|LANÇAMENTOS)$",
    _re.IGNORECASE,
)

def _normalizar_url_stream(u: str) -> str:
    s = (u or "").strip()
    if not s:
        return ""
    if s.lower().startswith("magnet:?"):
        m = _re.search(r"btih:([a-zA-Z0-9]+)", s, _re.I)
        return f"magnet:?xt=urn:btih:{m.group(1).lower()}" if m else s.lower()
    parsed = urlparse(s)
    scheme = (parsed.scheme or "https").lower()
    host = (parsed.hostname or "").lower()
    port = f":{parsed.port}" if parsed.port and not ((scheme == "http" and parsed.port == 80) or (scheme == "https" and parsed.port == 443)) else ""
    # [BLINDADO - REMOVE SUFIXO /ts EM ROTAS /play/]
    path = _re.sub(r"(/play/[^/]+)/ts$", r"\1", _re.sub(r"/+", "/", parsed.path or ""), flags=_re.I)
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{scheme}://{host}{port}{path}{query}"

def _extrair_serie_ep_m3u(titulo: str) -> tuple[str, int | None, int | None]:
    t = (titulo or "").strip()
    temp_num = None
    ep_num = None
    m_se = _re.search(r"(?:S|T)\s*(\d{1,2})\s*[\|\-:\.\s]*E(?:P)?\s*(\d{1,3})|(\d{1,2})\s*[xX]\s*(\d{1,3})", t, _re.I)
    if m_se:
        temp_num = int(m_se.group(1) or m_se.group(3))
        ep_num = int(m_se.group(2) or m_se.group(4))
    else:
        m_ep = _re.search(r"\bEP(?:IS[OÓ]DIO)?\s*(\d{1,3})\b", t, _re.I)
        if m_ep:
            ep_num = int(m_ep.group(1))
            m_temp = _re.search(r"\b(?:T|TEMPORADA)\s*(\d{1,2})\b", t, _re.I)
            temp_num = int(m_temp.group(1)) if m_temp else 1

    base = _re.sub(
        r"[\|\-\[\(]?\s*((S|T)\s*\d{1,2}\s*[\|\-:\.\s]*E(P)?\s*\d{1,3}|\d{1,2}\s*[xX]\s*\d{1,3}|TEMPORADA\s*\d{1,2}|EP(IS[OÓ]DIO)?\s*\d{1,3}).*$",
        "",
        t,
        flags=_re.I,
    )
    base = _re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", base)
    base = _re.sub(r"\s+", " ", base).strip(" -_|:")
    return (base or t or "Sem Título"), temp_num, ep_num

class ListaFixaReq(BaseModel):
    nome: str
    url: str
    horario_sync: str = "03:00"
    ativa: bool = True

def _classificar_item_m3u_rapido(titulo: str, grupo: str, url: str) -> str:
    txt = f"{grupo} {titulo} {url}".lower()
    if _re.search(r"\b(ufc|mma|boxe|futebol|brasileirao|brasileirão|libertadores|champions|nba|nfl|f1|formula 1|esporte|esportes)\b", txt):
        if "/series/" not in txt and "/movie/" not in txt:
            return "Esportes"
    if "/series/" in txt or _re.search(r"s\d{1,2}e\d{1,2}|\d{1,2}x\d{1,2}|temporada|episodio|episódio", txt):
        return "Anime" if "anime" in txt else "Série"
    if "anime" in txt:
        return "Anime"
    if "/movie/" in txt or "filme" in txt or "vod" in txt or txt.endswith((".mp4", ".mkv", ".avi")):
        return "Filme"
    return "TV ao Vivo"

def _extrair_attr_m3u(linha: str, attr: str) -> str:
    m = _re.search(f'{attr}="([^"]*)"', linha, _re.IGNORECASE)
    return m.group(1).strip() if m else ""

async def _atualizar_status_lista_fixa(client, lista_id: int, sb_key: str, dados: dict):
    try:
        await client.patch(
            f"{SUPABASE_URL}/rest/v1/listas_m3u_fixas?id=eq.{lista_id}",
            headers=sb_headers(sb_key),
            json=dados,
            timeout=10.0,
        )
    except Exception:
        pass

# [BLINDADO - REFRESH VIEW AGRUPADA] Usar RPC oficial refresh_catalogo_agrupado_view sem parametros.
async def _refresh_view_agrupada(client, sb_key: str):
    try:
        await client.post(
            f"{SUPABASE_URL}/rest/v1/rpc/refresh_catalogo_agrupado_view",
            headers=sb_headers(sb_key),
            json={},
            timeout=120.0,
        )
    except Exception:
        pass

async def _filtrar_lote_ineditos(client, lote: list, sb_key: str) -> list:
    if not lote:
        return []
    tids = list({str(r["tmdb_id"]) for r in lote if r.get("tmdb_id")})
    tits = list({str(r.get("titulo") or "").strip() for r in lote if str(r.get("titulo") or "").strip()})
    ex_tid, ex_tit = set(), set()
    for i in range(0, len(tids), 40):
        try:
            q = ",".join(tids[i:i+40])
            r = await client.get(f"{SUPABASE_URL}/rest/v1/catalogo_midia?select=tmdb_id,temporada,episodio&tmdb_id=in.({q})", headers=sb_headers(sb_key), timeout=10.0)
            if r.status_code == 200:
                for x in r.json(): ex_tid.add((str(x.get("tmdb_id")), x.get("temporada"), x.get("episodio")))
        except Exception: pass
    for i in range(0, len(tits), 20):
        try:
            q = ",".join('"' + t.replace('"', "") + '"' for t in tits[i:i+20])
            r = await client.get(f"{SUPABASE_URL}/rest/v1/catalogo_midia?select=titulo,temporada,episodio&titulo=in.({q})", headers=sb_headers(sb_key), timeout=10.0)
            if r.status_code == 200:
                for x in r.json(): ex_tit.add((str(x.get("titulo") or "").strip().lower(), x.get("temporada"), x.get("episodio")))
        except Exception: pass
    novos = []
    for row in lote:
        tid = row.get("tmdb_id")
        tit = str(row.get("titulo") or "").strip().lower()
        epk = (row.get("temporada"), row.get("episodio"))
        _eh_s = str(row.get("categoria") or "").lower().startswith("s")
        if _eh_s and ((tid and any(x[0] == str(tid) for x in ex_tid)) or (tit and any(x[0] == tit for x in ex_tit))):
            continue
        if (tid and (str(tid), *epk) in ex_tid) or (tit and (tit, *epk) in ex_tit):
            continue
        if tid: ex_tid.add((str(tid), *epk))
        if tit: ex_tit.add((tit, *epk))
        novos.append(row)
    return novos

async def _enviar_lote_supabase(client, lote: list, sb_key: str):
    lote = await _filtrar_lote_ineditos(client, lote, sb_key)
    if not lote:
        return 0
    headers = dict(sb_headers(sb_key))
    headers["Prefer"] = "resolution=ignore-duplicates,return=minimal"
    for tentativa in range(3):
        try:
            res = await client.post(
                "https://vps-e2db130e.vps.ovh.ca/vps-db/inserir_lote",
                headers={"X-Vps-Key": "cinemax_vps_2026"},
                json={"itens": lote},
                timeout=30.0,
            )
            if res.status_code in (200, 201, 204):
                return len(lote)
            if res.status_code in (429, 500, 502, 503, 504):
                await _asyncio.sleep(1.0 * (tentativa + 1))
                continue
            return 0
        except Exception:
            await _asyncio.sleep(1.0 * (tentativa + 1))
    return 0

async def _montar_item_enriquecido(client: httpx.AsyncClient, titulo: str, grupo: str, logo: str, url_norm: str, tmdb_key: str) -> dict:
    cat = _classificar_item_m3u_rapido(titulo, grupo, url_norm)
    fmt = "torrent" if url_norm.startswith("magnet:?") else ("m3u8" if ".m3u8" in url_norm.lower() else ("mkv" if ".mkv" in url_norm.lower() else ("mp4" if ".mp4" in url_norm.lower() else "ts")))
    titulo_base, temp_num, ep_num = _extrair_serie_ep_m3u(titulo)
    if (temp_num is not None or ep_num is not None) and cat == "Filme":
        cat = "Série"

    grupo_limpo = (grupo or "").strip()
    eh_plat = bool(_PLATAFORMAS_REGEX.match(grupo_limpo))
    genero_inicial = "" if (eh_plat or not grupo_limpo or grupo_limpo.lower() == "geral") else grupo_limpo[:100]

    meta = {}
    if cat not in ("TV ao Vivo", "TV Ao Vivo", "Esportes") and tmdb_key:
        chave_meta = f"{cat}:{titulo_base.lower()}"
        if chave_meta in _CACHE_META_FIXAS:
            meta = _CACHE_META_FIXAS[chave_meta]
        else:
            async with _SEM_ENRIQUECER:
                meta = await enriquecer_tmdb_e_imdb(client, titulo_base, cat, tmdb_key)
            if len(_CACHE_META_FIXAS) < 4000:
                _CACHE_META_FIXAS[chave_meta] = meta
            await _asyncio.sleep(0.08)

    if cat not in ("TV ao Vivo", "TV Ao Vivo", "Esportes"):
        if meta.get("media_type") == "tv" and cat != "Anime":
            cat = "Série"
        elif meta.get("media_type") == "movie" and cat not in ("Série", "Anime"):
            cat = "Filme"

    titulo_obra = (meta.get("titulo") or titulo_base or titulo)[:240]
    if cat in ("Série", "Anime") and (temp_num or ep_num):
        s_str = f"S{temp_num:02d}" if temp_num else ""
        e_str = f"E{ep_num:02d}" if ep_num else ""
        titulo_final = f"{titulo_obra} {s_str}{e_str}".strip()[:240]
    else:
        titulo_final = titulo_obra

    genero_final = (meta.get("genero") or genero_inicial or ("Canal de TV" if cat in ("TV ao Vivo", "TV Ao Vivo") else ("Esportes" if cat == "Esportes" else "Geral")))[:100]
    ano_raw = meta.get("ano")
    ano_final = int(ano_raw) if ano_raw and str(ano_raw).isdigit() else None

    return {
        "titulo": titulo_final,
        "serie_nome": titulo_obra if cat in ("Série", "Anime") else None,
        "tmdb_id": meta.get("tmdb_id"),
        "nota_imdb": meta.get("nota_imdb"),
        "categoria": cat,
        "temporada": temp_num,
        "episodio": ep_num,
        "url_stream": url_norm,
        "formato": fmt,
        "capa_url": meta.get("capa_url") or logo or "",
        "banner_url": meta.get("banner_url") or "",
        "sinopse": meta.get("sinopse") or "",
        "genero": genero_final,
        "ano": ano_final,
        "resolucao": "HD",
        "tipo_audio": "Dublado",
        "idiomas_audio": ["PT-BR"],
        "aprovado": True,
        "link_ativo": True,
    }

# [BLINDADO - SYNC DELTA LEVE LANCAMENTOS]
async def _carregar_chaves_existentes(cl,sk):
 ex=set()
 for off in range(0,60000,1000):
  try:
   r=await cl.get(f"{SUPABASE_URL}/rest/v1/catalogo_midia?select=titulo,temporada,episodio&limit=1000&offset={off}",headers=sb_headers(sk),timeout=12.0)
   if r.status_code not in (200,206):break
   rw=r.json() or []
   for x in rw:
    t=str(x.get("titulo") or "").strip().lower()
    if t:ex.add((t,x.get("temporada"),x.get("episodio")))
   if len(rw)<1000:break
   await _asyncio.sleep(0.05)
  except Exception:break
 return ex

async def _motor_sync_lista_fixa(lista_id: int, url: str, nome: str = ""):
    if lista_id in _sync_em_execucao:
        return
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "") or SUPABASE_KEY
    tmdb_key = (os.getenv("TMDB_API_KEY") or os.getenv("TMDB_KEY") or TMDB_API_KEY or "").strip()
    if not sb_key:
        return

    _sync_em_execucao.add(lista_id)
    total_lido = 0
    total_salvo = 0
    lote = []
    vistas_na_sessao = set()
    chaves_ex = set()

    async with httpx.AsyncClient(follow_redirects=True, timeout=None) as client:
        try:
            chaves_ex = await _carregar_chaves_existentes(client, sb_key)
            await _atualizar_status_lista_fixa(client, lista_id, sb_key, {"rodando": True, "status_texto": f"Delta leve: {len(chaves_ex)} ja no catalogo..."})

            meta_atual = None
            # [BLINDADO - HEADERS ANTI 403 M3U] Multiplos User-Agents de players IPTV + Chrome completo contra bloqueio 403.
            tentativas_headers = [
                {"User-Agent": "VLC/3.0.20 LibVLC/3.0.20", "Accept": "*/*"},
                {"User-Agent": "TiviMate/4.7.0 (Linux; Android 12)", "Accept": "*/*"},
                {"User-Agent": "IPTVSmartersPlayer", "Accept": "*/*"},
                {"User-Agent": "Mozilla/5.0 (Linux; Android 13; SM-S918B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36", "Accept": "text/html,application/xhtml+xml,*/*;q=0.8", "Accept-Language": "pt-BR,pt;q=0.9", "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none", "Upgrade-Insecure-Requests": "1"},
                {"User-Agent": "Dalvik/2.1.0 (Linux; U; Android 12; TV Box)", "Accept": "*/*"},
            ]
            urls_teste = [url]
            if url.lower().startswith("https://"):
                urls_teste.append("http://" + url[8:])
            _px_base = (os.getenv("M3U_PROXY_URL", "") or "").rstrip("/")
            _px_tok = os.getenv("M3U_PROXY_TOKEN", "")
            if _px_base and _px_tok:
                from urllib.parse import quote as _urlquote
                urls_teste.insert(0, _px_base + "/m3u-proxy?url=" + _urlquote(url, safe=""))

            conectou = False
            ultimo_erro = None
            for u_try in urls_teste:
                for h_try in tentativas_headers:
                    try:
                        _h_req = dict(h_try)
                        if _px_base and u_try.startswith(_px_base + "/m3u-proxy"):
                            _h_req["X-Proxy-Token"] = _px_tok
                        async with client.stream("GET", u_try, headers=_h_req) as resp:
                            if resp.status_code == 403:
                                ultimo_erro = f"403 Forbidden ({h_try['User-Agent']})"
                                continue
                            resp.raise_for_status()
                            conectou = True
                            async for linha_raw in resp.aiter_lines():
                                linha = linha_raw.strip()
                                if not linha:
                                    continue
                                while lista_id in _sync_pausadas:
                                    await _atualizar_status_lista_fixa(client, lista_id, sb_key, {"rodando": True, "status_texto": f"Pausado em {total_lido} itens..."})
                                    await _asyncio.sleep(1.5)
                                if linha.startswith("#EXTINF"):
                                    titulo = linha.split(",", 1)[1].strip() if "," in linha else "Sem título"
                                    grupo = _extrair_attr_m3u(linha, "group-title") or "Geral"
                                    logo = _extrair_attr_m3u(linha, "tvg-logo")
                                    meta_atual = (titulo, grupo, logo)
                                elif not linha.startswith("#") and (linha.startswith("http://") or linha.startswith("https://") or linha.lower().startswith("magnet:?")):
                                    url_norm = _normalizar_url_stream(linha)
                                    if not url_norm or url_morta(url_norm):
                                        meta_atual = None
                                        continue
                                    # Link exatamente igual: ignora e passa para o proximo
                                    if url_norm in vistas_na_sessao:
                                        meta_atual = None
                                        continue
                                    vistas_na_sessao.add(url_norm)

                                    titulo, grupo, logo = meta_atual or ("Canal", "Geral", "")
                                    meta_atual = None
                                    if eh_conteudo_adulto(titulo, grupo, url_norm):
                                        continue

                                    total_lido += 1
                                    tb, tp, ep = _extrair_serie_ep_m3u(titulo)
                                    ck = (tb.strip().lower(), tp, ep)
                                    if ck in chaves_ex:
                                        if total_lido % 2500 == 0: await _atualizar_status_lista_fixa(client, lista_id, sb_key, {"total_lido": total_lido, "status_texto": f"Varrendo novidades: {total_lido} ({total_salvo} novos)"})
                                        continue
                                    chaves_ex.add(ck)
                                    if total_salvo >= 400:
                                        continue
                                    _it = await _montar_item_enriquecido(client, titulo, grupo, logo, url_norm, tmdb_key)
                                    _ano_i = int(str(_it.get("ano") or 0)[:4]) if str(_it.get("ano") or "")[:4].isdigit() else 0
                                    if _ano_i > 0 and _ano_i < 2025:
                                        continue
                                    lote.append(_it)
                                    if len(lote) >= 100:
                                        total_salvo += await _enviar_lote_supabase(client, lote, sb_key)
                                        lote.clear()
                                        await _atualizar_status_lista_fixa(client, lista_id, sb_key, {"total_lido": total_lido, "status_texto": f"Novidades: {total_lido} ({total_salvo} novos)"})
                                        await _asyncio.sleep(0.8)
                        if conectou:
                            break
                    except Exception as ex:
                        ultimo_erro = str(ex)
                if conectou:
                    break

            if not conectou:
                raise RuntimeError(ultimo_erro or "403 Forbidden em todas as tentativas")

            if lote:
                salvos_now = await _enviar_lote_supabase(client, lote, sb_key)
                total_salvo += salvos_now
                lote.clear()

            await _atualizar_status_lista_fixa(client, lista_id, sb_key, {
                "rodando": True,
                "total_lido": total_lido,
                "status_texto": f"Atualizando espelho do catalogo ({total_lido} itens processados)...",
            })
            await _refresh_view_agrupada(client, sb_key)

            agora_iso = _dt.datetime.utcnow().isoformat() + "Z"
            await _atualizar_status_lista_fixa(client, lista_id, sb_key, {
                "rodando": False,
                "ultimo_sync": agora_iso,
                "total_lido": total_lido,
                "status_texto": f"Concluído: {total_lido} itens categorizados e enriquecidos (duplicatas exatas ignoradas)",
            })
        except Exception as e:
            await _atualizar_status_lista_fixa(client, lista_id, sb_key, {
                "rodando": False,
                "total_lido": total_lido,
                "status_texto": f"Erro após {total_lido} itens: {str(e)[:120]}",
            })
        finally:
            _sync_em_execucao.discard(lista_id)

async def _loop_agendador_listas_fixas():
    await _asyncio.sleep(15)
    while True:
        try:
            sb_key = os.getenv("SUPABASE_SERVICE_KEY", "") or SUPABASE_KEY
            if sb_key:
                agora_br = _dt.datetime.utcnow() - _dt.timedelta(hours=3)
                hhmm = agora_br.strftime("%H:%M")
                hoje = agora_br.strftime("%Y-%m-%d")
                async with httpx.AsyncClient(timeout=15.0) as client:
                    res = await client.get(
                        f"{SUPABASE_URL}/rest/v1/listas_m3u_fixas?ativa=eq.true&select=*",
                        headers=sb_headers(sb_key),
                    )
                    if res.status_code == 200:
                        for item in res.json():
                            lid = item.get("id")
                            if item.get("horario_sync") == hhmm and _ultimo_disparo_dia.get(lid) != hoje:
                                _ultimo_disparo_dia[lid] = hoje
                                _asyncio.create_task(_motor_sync_lista_fixa(lid, item["url"], item.get("nome", "")))
        except Exception:
            pass
        await _asyncio.sleep(45)

async def _reindexar_todos_usuarios_bg():
    sb = os.getenv("SUPABASE_SERVICE_KEY", "") or SUPABASE_KEY
    try:
        async with httpx.AsyncClient(timeout=15.0) as cl:
            r = await cl.get(f"{SUPABASE_URL}/rest/v1/usuarios_acesso?select=codigo&ativo=eq.true&limit=200", headers=sb_headers(sb))
            us = (r.json() or []) if r.status_code == 200 else []
        for u in us:
            cod = str(u.get("codigo") or "").strip().upper()
            if cod:
                await _indexar_listas_usuario_bg(cod, True)
                await _asyncio.sleep(2)
    except Exception:
        pass

async def _loop_watchdog_supabase():
    await _asyncio.sleep(25)
    await _reindexar_todos_usuarios_bg()
    caiu = False
    while True:
        await _asyncio.sleep(90)
        sb = os.getenv("SUPABASE_SERVICE_KEY", "") or SUPABASE_KEY
        try:
            async with httpx.AsyncClient(timeout=8.0) as cl:
                r = await cl.get(f"{SUPABASE_URL}/rest/v1/usuarios_acesso?select=codigo&ativo=eq.true&limit=1", headers=sb_headers(sb))
            if r.status_code == 200:
                if caiu:
                    caiu = False
                    await _asyncio.sleep(5)
                    await _reindexar_todos_usuarios_bg()
            else:
                caiu = True
        except Exception:
            caiu = True

@app.on_event("startup")
async def _iniciar_watchdog_supabase():
    _asyncio.create_task(_loop_watchdog_supabase())

@app.on_event("startup")
async def _iniciar_agendador_fixas():
    _asyncio.create_task(_loop_agendador_listas_fixas())

@app.get("/listas-fixas")
async def listar_listas_fixas():
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "") or SUPABASE_KEY
    async with httpx.AsyncClient(timeout=15.0) as client:
        res = await client.get(
            f"{SUPABASE_URL}/rest/v1/listas_m3u_fixas?order=id.asc",
            headers=sb_headers(sb_key),
        )
        return res.json() if res.status_code == 200 else []

@app.post("/listas-fixas")
async def salvar_lista_fixa(req: ListaFixaReq):
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "") or SUPABASE_KEY
    headers = dict(sb_headers(sb_key))
    headers["Prefer"] = "resolution=merge-duplicates,return=representation"
    payload = {
        "nome": req.nome.strip(),
        "url": _normalizar_url_stream(req.url),
        "horario_sync": req.horario_sync.strip(),
        "ativa": req.ativa,
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        res = await client.post(
            f"{SUPABASE_URL}/rest/v1/listas_m3u_fixas?on_conflict=url",
            headers=headers,
            json=payload,
        )
        if res.status_code not in (200, 201):
            raise HTTPException(status_code=400, detail=res.text)
        return res.json()

@app.delete("/listas-fixas/{lista_id}")
async def remover_lista_fixa(lista_id: int):
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "") or SUPABASE_KEY
    async with httpx.AsyncClient(timeout=15.0) as client:
        await client.delete(
            f"{SUPABASE_URL}/rest/v1/listas_m3u_fixas?id=eq.{lista_id}",
            headers=sb_headers(sb_key),
        )
    return {"ok": True}

@app.post("/listas-fixas/{lista_id}/sincronizar")
async def sincronizar_lista_fixa_agora(lista_id: int):
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "") or SUPABASE_KEY
    async with httpx.AsyncClient(timeout=15.0) as client:
        res = await client.get(
            f"{SUPABASE_URL}/rest/v1/listas_m3u_fixas?id=eq.{lista_id}&select=*",
            headers=sb_headers(sb_key),
        )
        itens = res.json() if res.status_code == 200 else []
        if not itens:
            raise HTTPException(status_code=404, detail="Lista fixa não encontrada")
        item = itens[0]
        await client.patch(
            f"{SUPABASE_URL}/rest/v1/listas_m3u_fixas?id=eq.{lista_id}",
            headers=sb_headers(sb_key),
            json={"rodando": True, "status_texto": "Iniciando enriquecimento e envio em lotes..."},
        )
    _asyncio.create_task(_motor_sync_lista_fixa(lista_id, item["url"], item.get("nome", "")))
    return {"ok": True, "mensagem": "Sincronização enriquecida em lotes iniciada"}

@app.post("/listas-fixas/{lista_id}/pausar")
async def pausar_lista_fixa(lista_id: int):
    _sync_pausadas.add(lista_id)
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "") or SUPABASE_KEY
    async with httpx.AsyncClient(timeout=10.0) as client:
        await _atualizar_status_lista_fixa(client, lista_id, sb_key, {"rodando": True, "status_texto": "Pausado pelo admin..."})
    return {"ok": True, "pausada": True}

@app.post("/listas-fixas/{lista_id}/continuar")
async def continuar_lista_fixa(lista_id: int):
    _sync_pausadas.discard(lista_id)
    if lista_id not in _sync_em_execucao:
        return await sincronizar_lista_fixa_agora(lista_id)
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "") or SUPABASE_KEY
    async with httpx.AsyncClient(timeout=10.0) as client:
        await _atualizar_status_lista_fixa(client, lista_id, sb_key, {"rodando": True, "status_texto": "Retomando sincronizacao..."})
    return {"ok": True, "pausada": False}


# ==============================================================================
# AUDITORIA CONTÍNUA DA MADRUGADA (02:00 - 06:00 BRT) - 500 EM 500 LINKS
# ==============================================================================
import os as _aud_os
import asyncio as _aud_asyncio
import httpx as _aud_httpx
from datetime import datetime as _aud_dt, timezone as _aud_tz, timedelta as _aud_td
from fastapi import Body as _aud_Body

_AUD_BRT = _aud_tz(_aud_td(hours=-3))
_AUD_LOCK = _aud_asyncio.Lock()
_AUD_TASK_STARTED = False

def _aud_sb_creds():
    url = (
        _aud_os.getenv("SUPABASE_URL")
        or globals().get("SUPABASE_URL")
        or "https://kuziampmbltqdqkqyrlb.supabase.co"
    ).rstrip("/")
    key = (
        _aud_os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        or _aud_os.getenv("SUPABASE_SERVICE_KEY")
        or _aud_os.getenv("SUPABASE_KEY")
        or globals().get("SUPABASE_SERVICE_KEY")
        or globals().get("SUPABASE_KEY")
        or ""
    ).strip()
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    return url, headers

def _aud_hora_brt():
    return _aud_dt.now(_AUD_BRT)

def _aud_na_janela(inicio_str: str, fim_str: str) -> bool:
    agora = _aud_hora_brt().strftime("%H:%M")
    if inicio_str <= fim_str:
        return inicio_str <= agora < fim_str
    return agora >= inicio_str or agora < fim_str

async def _aud_ler_estado(client: _aud_httpx.AsyncClient, sb_url: str, headers: dict) -> dict:
    padrao = {
        "id": "principal",
        "habilitada": True,
        "janela_inicio": "02:00",
        "janela_fim": "06:00",
        "tamanho_lote": 500,
        "status": "aguardando_janela",
        "em_execucao": False,
        "total_verificados": 0,
        "total_ativos": 0,
        "total_quebrados": 0,
        "lotes_executados": 0,
        "ultimo_lote_em": None,
        "ultimo_erro": "",
    }
    try:
        r = await client.get(
            f"{sb_url}/rest/v1/auditoria_estado?id=eq.principal&limit=1",
            headers=headers,
            timeout=15,
        )
        if r.status_code == 200 and r.json():
            padrao.update(r.json()[0])
    except Exception as e:
        padrao["ultimo_erro"] = str(e)[:200]
    return padrao

async def _aud_salvar_estado(client: _aud_httpx.AsyncClient, sb_url: str, headers: dict, patch: dict):
    patch["atualizado_em"] = _aud_dt.now(_aud_tz.utc).isoformat()
    try:
        await client.patch(
            f"{sb_url}/rest/v1/auditoria_estado?id=eq.principal",
            headers={**headers, "Prefer": "return=minimal"},
            json=patch,
            timeout=15,
        )
    except Exception:
        pass

async def _aud_testar_url(client: _aud_httpx.AsyncClient, url: str) -> tuple:
    u = (url or "").strip()
    if not u:
        return False, "vazia"
    if u.lower().startswith("magnet:"):
        return True, "magnet"
    req_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
        "Accept": "*/*",
    }
    try:
        r = await client.head(u, headers=req_headers, timeout=6.0, follow_redirects=True)
        if 200 <= r.status_code < 400:
            return True, f"HEAD {r.status_code}"
        if r.status_code in (404, 410):
            return False, f"HTTP {r.status_code}"
    except Exception:
        pass
    try:
        async with client.stream(
            "GET",
            u,
            headers={**req_headers, "Range": "bytes=0-1"},
            timeout=7.0,
            follow_redirects=True,
        ) as r:
            if 200 <= r.status_code < 400 or r.status_code == 416:
                return True, f"GET {r.status_code}"
            if r.status_code in (404, 410):
                return False, f"HTTP {r.status_code}"
            return False, f"GET {r.status_code}"
    except Exception as e:
        return False, type(e).__name__

async def _aud_refresh_view(client: _aud_httpx.AsyncClient, sb_url: str, headers: dict):
    try:
        await client.post(
            f"{sb_url}/rest/v1/rpc/refresh_catalogo_agrupado_view",
            headers=headers,
            json={},
            timeout=125,
        )
    except Exception:
        pass

async def _aud_executar_um_lote(origem: str = "madrugada") -> dict:
    if _AUD_LOCK.locked():
        return {"ok": False, "mensagem": "Já existe um lote de auditoria em execução."}
    async with _AUD_LOCK:
        sb_url, headers = _aud_sb_creds()
        async with _aud_httpx.AsyncClient(verify=False) as client:
            estado = await _aud_ler_estado(client, sb_url, headers)
            limite = max(50, min(int(estado.get("tamanho_lote") or 500), 500))
            await _aud_salvar_estado(
                client,
                sb_url,
                headers,
                {"em_execucao": True, "status": f"auditando ({origem})", "ultimo_erro": ""},
            )
            try:
                r = await client.get(
                    f"{sb_url}/rest/v1/catalogo_midia"
                    f"?select=id,url_stream,falhas_auditoria"
                    f"&aprovado=eq.true&link_ativo=eq.true"
                    f"&order=ultima_verificacao.asc.nullsfirst,id.asc"
                    f"&limit={limite}",
                    headers=headers,
                    timeout=30,
                )
                if r.status_code not in (200, 206):
                    raise RuntimeError(f"Erro ao buscar fila: HTTP {r.status_code} {r.text[:160]}")
                itens = r.json() or []
                if not itens:
                    await _aud_salvar_estado(
                        client,
                        sb_url,
                        headers,
                        {"em_execucao": False, "status": "fila_vazia"},
                    )
                    return {"ok": True, "verificados": 0, "ativos": 0, "quebrados": 0}

                sem = _aud_asyncio.Semaphore(15)
                agora_iso = _aud_dt.now(_aud_tz.utc).isoformat()
                ativos_lote = 0
                quebrados_lote = 0

                async def _processar(item: dict):
                    nonlocal ativos_lote, quebrados_lote
                    midia_id = item["id"]
                    falhas_ant = int(item.get("falhas_auditoria") or 0)
                    async with sem:
                        ok, motivo = await _aud_testar_url(client, item.get("url_stream", ""))
                    if ok:
                        ativos_lote += 1
                        payload = {
                            "ultima_verificacao": agora_iso,
                            "falhas_auditoria": 0,
                            "link_ativo": True,
                        }
                    else:
                        novas_falhas = falhas_ant + 1
                        definitivo = ("404" in motivo) or ("410" in motivo) or (novas_falhas >= 2)
                        if definitivo:
                            quebrados_lote += 1
                        payload = {
                            "ultima_verificacao": agora_iso,
                            "falhas_auditoria": novas_falhas,
                            "link_ativo": not definitivo,
                        }
                    try:
                        await client.patch(
                            f"{sb_url}/rest/v1/catalogo_midia?id=eq.{midia_id}",
                            headers={**headers, "Prefer": "return=minimal"},
                            json=payload,
                            timeout=15,
                        )
                    except Exception:
                        pass

                await _aud_asyncio.gather(*[_processar(it) for it in itens])

                novo_total_verif = int(estado.get("total_verificados") or 0) + len(itens)
                novo_total_ativos = int(estado.get("total_ativos") or 0) + ativos_lote
                novo_total_quebrados = int(estado.get("total_quebrados") or 0) + quebrados_lote
                novos_lotes = int(estado.get("lotes_executados") or 0) + 1

                if quebrados_lote > 0:
                    await _aud_refresh_view(client, sb_url, headers)

                await _aud_salvar_estado(
                    client,
                    sb_url,
                    headers,
                    {
                        "em_execucao": False,
                        "status": "aguardando_proximo_lote" if origem == "madrugada" else "concluido",
                        "total_verificados": novo_total_verif,
                        "total_ativos": novo_total_ativos,
                        "total_quebrados": novo_total_quebrados,
                        "lotes_executados": novos_lotes,
                        "ultimo_lote_em": agora_iso,
                        "ultimo_erro": "",
                    },
                )
                return {
                    "ok": True,
                    "verificados": len(itens),
                    "ativos": ativos_lote,
                    "quebrados": quebrados_lote,
                }
            except Exception as e:
                await _aud_salvar_estado(
                    client,
                    sb_url,
                    headers,
                    {"em_execucao": False, "status": "erro", "ultimo_erro": str(e)[:250]},
                )
                return {"ok": False, "erro": str(e)}

async def _aud_loop_madrugada():
    await _aud_asyncio.sleep(10)
    while True:
        try:
            sb_url, headers = _aud_sb_creds()
            async with _aud_httpx.AsyncClient(verify=False) as client:
                estado = await _aud_ler_estado(client, sb_url, headers)
            habilitada = bool(estado.get("habilitada", True))
            ini = str(estado.get("janela_inicio") or "02:00")
            fim = str(estado.get("janela_fim") or "06:00")
            if habilitada and _aud_na_janela(ini, fim):
                await _aud_executar_um_lote(origem="madrugada")
                await _aud_asyncio.sleep(15)
            else:
                await _aud_asyncio.sleep(60)
        except Exception:
            await _aud_asyncio.sleep(60)

@app.on_event("startup")
async def _aud_startup_worker():
    global _AUD_TASK_STARTED
    if not _AUD_TASK_STARTED:
        _AUD_TASK_STARTED = True
        _aud_asyncio.create_task(_aud_loop_madrugada())

@app.get("/auditoria/status")
async def auditoria_status():
    sb_url, headers = _aud_sb_creds()
    async with _aud_httpx.AsyncClient(verify=False) as client:
        estado = await _aud_ler_estado(client, sb_url, headers)
    agora_brt = _aud_hora_brt().strftime("%H:%M")
    ini = str(estado.get("janela_inicio") or "02:00")
    fim = str(estado.get("janela_fim") or "06:00")
    return {
        **estado,
        "hora_brasilia": agora_brt,
        "dentro_da_janela": _aud_na_janela(ini, fim),
        "rodando_agora": _AUD_LOCK.locked(),
    }

@app.post("/auditoria/rodar-lote")
async def auditoria_rodar_lote():
    if _AUD_LOCK.locked():
        return {"ok": False, "mensagem": "Auditoria já está rodando um lote."}
    _aud_asyncio.create_task(_aud_executar_um_lote(origem="manual"))
    return {"ok": True, "mensagem": "Lote de 500 links iniciado em segundo plano."}

@app.get("/auditoria/tick")
async def auditoria_tick():
    sb_url, headers = _aud_sb_creds()
    async with _aud_httpx.AsyncClient(verify=False) as client:
        estado = await _aud_ler_estado(client, sb_url, headers)
    ini = str(estado.get("janela_inicio") or "02:00")
    fim = str(estado.get("janela_fim") or "06:00")
    if estado.get("habilitada", True) and _aud_na_janela(ini, fim) and not _AUD_LOCK.locked():
        _aud_asyncio.create_task(_aud_executar_um_lote(origem="madrugada"))
        return {"ok": True, "acao": "lote_iniciado", "hora_brasilia": _aud_hora_brt().strftime("%H:%M")}
    return {"ok": True, "acao": "aguardando", "hora_brasilia": _aud_hora_brt().strftime("%H:%M")}

@app.post("/auditoria/config")
async def auditoria_config(dados: dict = _aud_Body(...)):
    sb_url, headers = _aud_sb_creds()
    permitidos = {}
    for k in ("habilitada", "janela_inicio", "janela_fim", "tamanho_lote"):
        if k in dados:
            permitidos[k] = dados[k]
    async with _aud_httpx.AsyncClient(verify=False) as client:
        await _aud_salvar_estado(client, sb_url, headers, permitidos)
        estado = await _aud_ler_estado(client, sb_url, headers)
    return {"ok": True, "estado": estado}

@app.get("/auditoria/quebrados")
async def auditoria_quebrados(limit: int = 100):
    sb_url, headers = _aud_sb_creds()
    lim = max(1, min(limit, 200))
    async with _aud_httpx.AsyncClient(verify=False) as client:
        r = await client.get(
            f"{sb_url}/rest/v1/catalogo_midia"
            f"?select=id,titulo,categoria,url_stream,falhas_auditoria,ultima_verificacao"
            f"&link_ativo=eq.false"
            f"&order=ultima_verificacao.desc.nullslast"
            f"&limit={lim}",
            headers=headers,
            timeout=20,
        )
        if r.status_code in (200, 206):
            return {"ok": True, "itens": r.json()}
        return {"ok": False, "itens": [], "erro": r.text[:200]}

@app.post("/auditoria/reativar/{midia_id}")
async def auditoria_reativar(midia_id: str):
    sb_url, headers = _aud_sb_creds()
    async with _aud_httpx.AsyncClient(verify=False) as client:
        r = await client.patch(
            f"{sb_url}/rest/v1/catalogo_midia?id=eq.{midia_id}",
            headers={**headers, "Prefer": "return=minimal"},
            json={"link_ativo": True, "falhas_auditoria": 0},
            timeout=15,
        )
    return {"ok": r.status_code in (200, 204)}

@app.delete("/auditoria/item/{midia_id}")
async def auditoria_excluir(midia_id: str):
    sb_url, headers = _aud_sb_creds()
    async with _aud_httpx.AsyncClient(verify=False) as client:
        r = await client.delete(
            f"{sb_url}/rest/v1/catalogo_midia?id=eq.{midia_id}",
            headers={**headers, "Prefer": "return=minimal"},
            timeout=15,
        )
    return {"ok": r.status_code in (200, 204)}

@app.post("/auditoria/refresh-view")
async def auditoria_refresh_view_endpoint():
    sb_url, headers = _aud_sb_creds()
    async with _aud_httpx.AsyncClient(verify=False) as client:
        await _aud_refresh_view(client, sb_url, headers)
    return {"ok": True, "mensagem": "catalogo_agrupado_view atualizada."}


# [BLINDADO - REFRESH MAT VIEW AUTOMATICO] Atualiza a catalogo_agrupado_mat no Supabase sob demanda ou apos sync.
async def _refresh_catalogo_mat_supabase() -> bool:
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    if not sb_key:
        return False
    try:
        async with httpx.AsyncClient(timeout=180.0) as client:
            r = await client.post(
                f"{SUPABASE_URL}/rest/v1/rpc/refresh_catalogo_mat",
                headers=sb_headers(sb_key),
                json={},
            )
            return r.status_code in (200, 204)
    except Exception:
        return False


@app.get("/catalog/refresh-mat")
async def catalog_refresh_mat():
    ok = await _refresh_catalogo_mat_supabase()
    return {"ok": ok, "view": "catalogo_agrupado_mat"}


# [BLINDADO - TMDB PLATAFORMAS OFICIAL BR CACHE 6H] Catalogo oficial TMDB Brasil por plataforma com lancamentos no topo.
_PLAT_CACHE = {}
_PLAT_PROVIDERS = {
    "netflix": "8",
    "prime": "119",
    "primevideo": "119",
    "amazon": "119",
    "disney": "337",
    "disney+": "337",
    "hbo": "1899|384",
    "hbomax": "1899|384",
    "max": "1899|384",
    "telecine": "227|307",
    "globoplay": "307",
    "apple": "350",
    "appletv": "350",
    "paramount": "531",
}

@app.get("/tmdb/plataforma/{slug}")
async def tmdb_catalogo_plataforma(slug: str):
    import time as _t, asyncio as _a, re as _r
    chave = _r.sub(r"[^a-z0-9+]", "", (slug or "").lower())
    prov = _PLAT_PROVIDERS.get(chave)
    if not prov:
        for k, v in _PLAT_PROVIDERS.items():
            if k in chave or chave in k:
                prov = v
                chave = k
                break
    if not prov:
        return {"ok": False, "erro": "Plataforma desconhecida", "itens": [], "tmdb_ids": [], "titulos": []}

    now = _t.time()
    cached = _PLAT_CACHE.get(chave)
    if cached and (now - cached["ts"]) < 21600:
        return cached["data"]

    tmdb_key = os.getenv("TMDB_API_KEY", "").strip()
    if not tmdb_key:
        return {"ok": False, "erro": "TMDB_API_KEY ausente", "itens": [], "tmdb_ids": [], "titulos": []}

    urls = []
    for pg in range(1, 6):
        urls.append((False, f"https://api.themoviedb.org/3/discover/movie?api_key={tmdb_key}&language=pt-BR&watch_region=BR&with_watch_providers={prov}&sort_by=popularity.desc&page={pg}"))
        urls.append((True, f"https://api.themoviedb.org/3/discover/tv?api_key={tmdb_key}&language=pt-BR&watch_region=BR&with_watch_providers={prov}&sort_by=popularity.desc&page={pg}"))
    for pg in range(1, 3):
        urls.append((False, f"https://api.themoviedb.org/3/discover/movie?api_key={tmdb_key}&language=pt-BR&watch_region=BR&with_watch_providers={prov}&sort_by=primary_release_date.desc&vote_count.gte=15&page={pg}"))
        urls.append((True, f"https://api.themoviedb.org/3/discover/tv?api_key={tmdb_key}&language=pt-BR&watch_region=BR&with_watch_providers={prov}&sort_by=first_air_date.desc&vote_count.gte=15&page={pg}"))

    vistos = set()
    itens = []
    async with httpx.AsyncClient(timeout=12.0) as client:
        async def _get(eh_s, u):
            try:
                r = await client.get(u)
                if r.status_code == 200:
                    return eh_s, r.json().get("results") or []
            except Exception:
                pass
            return eh_s, []

        res_list = await _a.gather(*[_get(s, u) for s, u in urls])
        for eh_s, rows in res_list:
            for it in rows:
                tid = it.get("id")
                if not tid:
                    continue
                k_dup = (int(tid), eh_s)
                if k_dup in vistos:
                    continue
                vistos.add(k_dup)
                tit = (it.get("name") if eh_s else it.get("title")) or ""
                orig = (it.get("original_name") if eh_s else it.get("original_title")) or ""
                dt = (it.get("first_air_date") if eh_s else it.get("release_date")) or ""
                ano = int(dt[:4]) if len(dt) >= 4 and dt[:4].isdigit() else 0
                pop = float(it.get("popularity") or 0.0)
                itens.append({
                    "tmdb_id": int(tid),
                    "titulo": tit.strip(),
                    "titulo_original": orig.strip(),
                    "is_serie": eh_s,
                    "ano": ano,
                    "popularidade": pop,
                })

    itens.sort(key=lambda x: (x["ano"], x["popularidade"]), reverse=True)
    data = {
        "ok": True,
        "plataforma": chave,
        "total": len(itens),
        "tmdb_ids": [x["tmdb_id"] for x in itens],
        "titulos": [x["titulo"] for x in itens if x["titulo"]],
        "itens": itens[:240],
    }
    _PLAT_CACHE[chave] = {"ts": now, "data": data}
    return data


# [BLINDADO - ADMIN USUARIOS 12H E TOTAL] Gestao de usuarios individuais com liberacao 12h ou total via SUPABASE_SERVICE_KEY.
@app.get("/admin/usuarios")
async def admin_listar_usuarios():
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    if not sb_key:
        return {"ok": False, "erro": "SUPABASE_SERVICE_KEY ausente", "usuarios": []}
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/usuarios_acesso?select=*&order=criado_em.desc&limit=200",
            headers=sb_headers(sb_key),
        )
        if r.status_code == 200:
            return {"ok": True, "usuarios": r.json()}
        return {"ok": False, "erro": r.text[:200], "usuarios": []}

@app.post("/admin/usuarios")
async def admin_salvar_usuario(dados: dict):
    import datetime as _dt
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    if not sb_key:
        return {"ok": False, "erro": "SUPABASE_SERVICE_KEY ausente"}
    nome = str(dados.get("nome") or "").strip()
    codigo = str(dados.get("codigo_acesso") or "").strip().upper()
    if not nome or not codigo:
        return {"ok": False, "erro": "Informe nome e codigo_acesso"}
    tipo = "12h" if str(dados.get("tipo_liberacao") or "total").lower() == "12h" else "total"
    expira = None
    if tipo == "12h":
        expira = (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(hours=12)).isoformat()
    # [BLINDADO - MULTIPLAS LISTAS POR USUARIO] Suporta 1 ou mais listas individuais (ativa/pausada) por usuario.
    listas_raw = dados.get("listas")
    listas_norm = []
    if isinstance(listas_raw, list):
        for idx, it in enumerate(listas_raw):
            if isinstance(it, dict) and str(it.get("url") or "").strip():
                listas_norm.append({
                    "id": str(it.get("id") or f"l_{idx+1}"),
                    "nome": str(it.get("nome") or f"Lista {idx+1}").strip(),
                    "url": str(it.get("url") or "").strip(),
                    "ativa": bool(it.get("ativa", True)),
                })
    payload = {
        "nome": nome,
        "codigo_acesso": codigo,
        "lista_usuario": str(dados.get("lista_usuario") or "").strip(),
        "lista_senha": str(dados.get("lista_senha") or "").strip(),
        "lista_host": str(dados.get("lista_host") or "").strip(),
        "listas": listas_norm,
        "tipo_liberacao": tipo,
        "ativo": bool(dados.get("ativo", True)),
        "expira_em": expira,
        "max_dispositivos": max(1, min(3, int(dados.get("max_dispositivos") or 1))),
    }
    hdr = dict(sb_headers(sb_key))
    hdr["Prefer"] = "resolution=merge-duplicates,return=representation"
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.post(
            f"{SUPABASE_URL}/rest/v1/usuarios_acesso?on_conflict=codigo_acesso",
            headers=hdr,
            json=payload,
        )
        if r.status_code in (200, 201):
            _asyncio.create_task(_indexar_listas_usuario_bg(codigo, True))
            return {"ok": True, "usuario": r.json()}
        return {"ok": False, "erro": r.text[:250]}

@app.post("/admin/usuarios/{uid}/acao")
async def admin_acao_usuario(uid: str, dados: dict):
    import datetime as _dt
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    if not sb_key:
        return {"ok": False, "erro": "SUPABASE_SERVICE_KEY ausente"}
    acao = str(dados.get("acao") or "").strip().lower()
    patch = {}
    if acao == "renovar_12h":
        patch = {
            "ativo": True,
            "tipo_liberacao": "12h",
            "expira_em": (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(hours=12)).isoformat(),
        }
    elif acao == "liberar_total":
        patch = {"ativo": True, "tipo_liberacao": "total", "expira_em": None}
    elif acao == "alternar_ativo":
        patch = {"ativo": bool(dados.get("ativo", True))}
    elif acao == "definir_limite":
        # [BLINDADO - LIMITE ATE 3 APPS POR USUARIO]
        patch = {"max_dispositivos": max(1, min(3, int(dados.get("max_dispositivos") or 1)))}
    elif acao == "limpar_dispositivos":
        patch = {"dispositivos": []}
    elif acao == "atualizar_listas":
        listas_raw = dados.get("listas") or []
        listas_norm = []
        if isinstance(listas_raw, list):
            for idx, it in enumerate(listas_raw):
                if isinstance(it, dict) and str(it.get("url") or "").strip():
                    listas_norm.append({
                        "id": str(it.get("id") or f"l_{idx+1}"),
                        "nome": str(it.get("nome") or f"Lista {idx+1}").strip(),
                        "url": str(it.get("url") or "").strip(),
                        "ativa": bool(it.get("ativa", True)),
                    })
        patch = {"listas": listas_norm}
    else:
        return {"ok": False, "erro": "Acao invalida"}
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.patch(
            f"{SUPABASE_URL}/rest/v1/usuarios_acesso?id=eq.{uid}",
            headers=sb_headers(sb_key),
            json=patch,
        )
        return {"ok": r.status_code in (200, 204), "status": r.status_code}

@app.delete("/admin/usuarios/{uid}")
async def admin_excluir_usuario(uid: str):
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    if not sb_key:
        return {"ok": False, "erro": "SUPABASE_SERVICE_KEY ausente"}
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.delete(
            f"{SUPABASE_URL}/rest/v1/usuarios_acesso?id=eq.{uid}",
            headers=sb_headers(sb_key),
        )
        return {"ok": r.status_code in (200, 204)}

@app.get("/tmdb/corrigir-anos")
async def tmdb_corrigir_anos(background_tasks: BackgroundTasks, limite: int = 2000):
    sb=os.getenv("SUPABASE_SERVICE_KEY","").strip(); tk=(os.getenv("TMDB_API_KEY") or os.getenv("TMDB_KEY") or "").strip()
    if not sb or not tk: raise HTTPException(500,"Chaves ausentes")
    async def _wk():
        sem=_tb_asyncio.Semaphore(6)
        async with httpx.AsyncClient(timeout=15.0,follow_redirects=True) as cl:
            rows=[]
            for off in range(0,limite,500):
                r=await cl.get(f"{SUPABASE_URL}/rest/v1/catalogo_midia?select=id,tmdb_id,titulo,categoria&ano=eq.2026&categoria=neq.TV%20Ao%20Vivo&limit=500&offset={off}",headers=sb_headers(sb))
                if r.status_code not in (200,206): break
                lt=r.json() or []; rows.extend(lt)
                if len(lt)<500: break
            async def _fx(row):
                async with sem:
                    tit=(row.get("titulo") or "").strip(); mt="tv" if any(x in (row.get("categoria") or "").lower() for x in ("serie","série","anime")) else "movie"; tid=row.get("tmdb_id")
                    try:
                        if not tid:
                            q=re.sub(r'\([^)]*\)|\[[^\]]*\]','',tit).strip()
                            rs=await cl.get(f"https://api.themoviedb.org/3/search/{mt}",params={"api_key":tk,"language":"pt-BR","query":q})
                            res=(rs.json().get("results") or []) if rs.status_code==200 else []
                            if res: tid=res[0].get("id")
                        if tid:
                            rd=await cl.get(f"https://api.themoviedb.org/3/{mt}/{tid}",params={"api_key":tk,"language":"pt-BR"})
                            if rd.status_code==200:
                                d=rd.json(); dt=(d.get("release_date") or d.get("first_air_date") or "")[:4]; pt={"tmdb_id":tid}
                                if dt.isdigit(): pt["ano"]=dt
                                if d.get("vote_average"): pt["nota_imdb"]=round(float(d["vote_average"]),1)
                                if d.get("overview"): pt["sinopse"]=d["overview"]
                                if d.get("genres"): pt["genero"]=", ".join(g["name"] for g in d["genres"][:3])
                                await cl.patch(f"{SUPABASE_URL}/rest/v1/catalogo_midia?id=eq.{row['id']}",headers=sb_headers(sb),json=pt)
                    except Exception: pass
            await _tb_asyncio.gather(*[_fx(r) for r in rows])
            try: await _aud_refresh_view(cl,SUPABASE_URL,sb_headers(sb))
            except Exception: pass
    background_tasks.add_task(_wk)
    return {"ok":True,"msg":f"Corrigindo ate {limite} titulos"}

# [BLINDADO - AUTO SYNC NUVEM IMDB TMDB 6H]
@app.on_event("startup")
async def _iniciar_auto_sync_nuvem():
    async def _loop_6h():
        await _tb_asyncio.sleep(3600)
        port = os.getenv("PORT", "10000")
        while True:
            try:
                try: await tmdb_sync_tendencias()
                except Exception: pass
                pass
            except Exception: pass
            await _tb_asyncio.sleep(21600)
    _tb_asyncio.create_task(_loop_6h())



# [BLINDADO - INDEXADOR NUVEM LISTAS USUARIO] SQLite local no Render (0% Disk IO no Supabase, 0 MB no celular)
import sqlite3 as _sq3
_USR_SYNC_RUN=set()
def _usr_db(cod:str)->str: return f"/tmp/usr_m3u_{cod}.db"
def _norm_usr_tit(t:str)->str:
    s=(t or "").lower()
    for a,b in (("á","a"),("à","a"),("â","a"),("ã","a"),("é","e"),("ê","e"),("í","i"),("ó","o"),("ô","o"),("õ","o"),("ú","u"),("ç","c")): s=s.replace(a,b)
    s=re.sub(r"^\[.*?\]\s*|^\(.*?\)\s*|^.*?\|\s*","",s)
    s=re.sub(r"\b(19|20)\d{2}\b|\b(fhd|uhd|4k|hd|sd|h265|hevc)\b","",s,flags=re.I)
    return re.sub(r"[^a-z0-9]","",s)

async def _usr_stream_sq3(cl,cn,url):
    hdrs=[{"User-Agent":"VLC/3.0.20 LibVLC/3.0.20"},{"User-Agent":"TiviMate/4.7.0 (Linux; Android 12)"},{"User-Agent":"IPTVSmartersPlayer"}]
    batch=[]; tit=""; cat=""; logo=""
    for ut in ([url]+(["http://"+url[8:]] if url.lower().startswith("https://") else [])):
        for h in hdrs:
            try:
                async with cl.stream("GET",ut,headers=h,timeout=45.0) as rp:
                    if rp.status_code!=200: continue
                    async for ln in rp.aiter_lines():
                        l=ln.strip()
                        if l.startswith("#EXTINF"):
                            tit=l.split(",")[-1].strip() if "," in l else ""
                            cat=_extrair_attr_m3u(l,"group-title"); logo=_extrair_attr_m3u(l,"tvg-logo")
                        elif l and not l.startswith("#") and (l.startswith("http") or l.lower().startswith("magnet:?")):
                            l=_normalizar_url_stream(l)
                            if tit and not eh_conteudo_adulto(tit,cat,l):
                                tb,tp,ep=_extrair_serie_ep_m3u(tit); tn=_norm_usr_tit(tb)
                                lu=l.lower();cl_l=(cat or "").lower()
                                vod=tp is not None or ep is not None or any(x in lu for x in (".mp4",".mkv",".avi","/movie/","/series/","magnet:?")) or any(x in cl_l for x in ("filme","movie","serie","série","novela","anime"))
                                cdb="TV Ao Vivo" if not vod else (cat[:80] or "VOD")
                                if len(tn)>=2: batch.append((tit[:240],tn[:180],cdb,tp,ep,l,logo[:300]))
                            tit=""
                            if len(batch)>=2000: cn.executemany("INSERT INTO fontes VALUES(?,?,?,?,?,?,?)",batch); batch.clear()
                    if batch: cn.executemany("INSERT INTO fontes VALUES(?,?,?,?,?,?,?)",batch); batch.clear()
                    return
            except Exception: pass

async def _indexar_listas_usuario_bg(cod: str, forcar: bool = False):
    cod = (cod or "").strip().upper()
    if not cod or cod in _USR_SYNC_RUN:
        return
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "").strip() or SUPABASE_KEY
    if not sb_key:
        return
    _USR_SYNC_RUN.add(cod)
    try:
        dbp = _usr_db(cod)
        tmp = dbp + ".tmp"
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as cl:
            r = await cl.get(f"{SUPABASE_URL}/rest/v1/usuarios_acesso?codigo_acesso=eq.{cod}&select=listas,ativo", headers=sb_headers(sb_key))
            if r.status_code != 200 or not r.json():
                return
            u = r.json()[0]
            if not u.get("ativo"):
                return
            urls = [str(x.get("url") or "").strip() for x in (u.get("listas") or []) if isinstance(x, dict) and x.get("ativa", True) and str(x.get("url") or "").strip()]
            if not urls:
                return
            if os.path.exists(tmp):
                os.remove(tmp)
            cn = _sq3.connect(tmp)
            cn.execute("CREATE TABLE IF NOT EXISTS fontes (titulo TEXT, titulo_norm TEXT, categoria TEXT, temporada INTEGER, episodio INTEGER, url_stream TEXT, logo TEXT)")
            # [BLINDADO - INDEXACAO PARALELA LISTAS USUARIO]
            await _tb_asyncio.gather(*[_usr_stream_sq3(cl, cn, u_it) for u_it in urls], return_exceptions=True)
            cn.execute("CREATE INDEX IF NOT EXISTS idx_tn ON fontes(titulo_norm)")
            cn.commit()
            cn.close()
            os.replace(tmp, dbp)
    except Exception:
        pass
    finally:
        _USR_SYNC_RUN.discard(cod)

@app.post("/acesso/validar")
async def acesso_validar(dados:dict):
    cod=str(dados.get("codigo") or "").strip().upper(); dev=str(dados.get("device_id") or "").strip()
    sb_key=os.getenv("SUPABASE_SERVICE_KEY","").strip() or SUPABASE_KEY
    if not cod or not sb_key: return {"ok":False,"motivo":"Dados ausentes"}
    async with httpx.AsyncClient(timeout=15.0) as cl:
        r=await cl.post(f"{SUPABASE_URL}/rest/v1/rpc/validar_acesso_usuario",headers=sb_headers(sb_key),json={"p_codigo":cod,"p_device_id":dev})
        return r.json() if r.status_code==200 else {"ok":False,"motivo":f"HTTP {r.status_code}"}

@app.post("/acesso/sincronizar")
async def acesso_sincronizar(dados:dict,background_tasks:BackgroundTasks):
    cod=str(dados.get("codigo") or "").strip().upper(); forcar=bool(dados.get("forcar",False))
    if not cod: return {"ok":False,"total":0,"indexando":False}
    dbp=_usr_db(cod); tot=0
    if os.path.exists(dbp):
        try:
            cn=_sq3.connect(dbp); tot=cn.execute("SELECT COUNT(*) FROM fontes").fetchone()[0]; cn.close()
        except Exception: tot=0
    if forcar or tot==0:
        background_tasks.add_task(_indexar_listas_usuario_bg,cod,forcar)
        return {"ok":True,"total":tot,"indexando":True}
    return {"ok":True,"total":tot,"indexando":cod in _USR_SYNC_RUN}

@app.post("/acesso/buscar")
async def acesso_buscar(dados:dict,background_tasks:BackgroundTasks):
    cod=str(dados.get("codigo") or "").strip().upper(); tn=str(dados.get("titulo_norm") or "").strip(); is_tv=bool(dados.get("is_tv",False))
    if not cod or len(tn)<2: return []
    dbp=_usr_db(cod)
    if not os.path.exists(dbp):
        await _indexar_listas_usuario_bg(cod,False)
        for _ in range(40):
            if os.path.exists(dbp) or cod not in _USR_SYNC_RUN: break
            await asyncio.sleep(0.5)
        if not os.path.exists(dbp): return []
    # [BLINDADO - BUSCA TV NUVEM SEM TRAVA CATEGORIA]
    cn=_sq3.connect(dbp)
    _tv="(categoria='TV Ao Vivo' OR (temporada IS NULL AND episodio IS NULL AND lower(url_stream) NOT LIKE '%.mp4%' AND lower(url_stream) NOT LIKE '%.mkv%' AND lower(url_stream) NOT LIKE '%/movie/%' AND lower(url_stream) NOT LIKE '%/series/%' AND lower(categoria) NOT LIKE '%filme%' AND lower(categoria) NOT LIKE '%movie%' AND lower(categoria) NOT LIKE '%serie%'))"
    if is_tv: rows=cn.execute(f"SELECT titulo,categoria,temporada,episodio,url_stream,logo FROM fontes WHERE {_tv} AND (titulo_norm=? OR titulo_norm LIKE ?) ORDER BY (titulo_norm=?) DESC, length(titulo_norm) ASC LIMIT 60",(tn,f"%{tn}%" if len(tn)>=3 else f"{tn}%",tn)).fetchall()
    else: rows=cn.execute(f"SELECT titulo,categoria,temporada,episodio,url_stream,logo FROM fontes WHERE NOT {_tv} AND (titulo_norm=? OR (length(?)>=4 AND titulo_norm LIKE ?)) ORDER BY (titulo_norm=?) DESC, length(titulo_norm) ASC, COALESCE(temporada,0) ASC, COALESCE(episodio,0) ASC",(tn,tn,f"%{tn}%",tn)).fetchall()
    cn.close()
    return [{"titulo":r[0],"categoria":r[1],"temporada":r[2],"episodio":r[3],"url_stream":r[4],"logo":r[5]} for r in rows]

_DISPAROS_3X_FEITO = {}
_HORARIOS_3X = ("06:00", "13:00", "20:00")

async def _executar_rotina_3x():
    try:
        await sports_jogos_do_dia(forcar=True)
    except Exception:
        pass
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "") or SUPABASE_KEY
    if not sb_key:
        return
    try:
        async with httpx.AsyncClient(timeout=15.0) as cl:
            ru = await cl.get(f"{SUPABASE_URL}/rest/v1/usuarios_acesso?ativo=eq.true&select=codigo_acesso", headers=sb_headers(sb_key))
            if ru.status_code == 200:
                for u in ru.json():
                    cod = str(u.get("codigo_acesso") or "").strip().upper()
                    if cod:
                        await _indexar_listas_usuario_bg(cod, True)
            rf = await cl.get(f"{SUPABASE_URL}/rest/v1/listas_m3u_fixas?ativa=eq.true&select=id,url,nome", headers=sb_headers(sb_key))
            if rf.status_code == 200:
                for it in rf.json():
                    await _motor_sync_lista_fixa(it["id"], it["url"], it.get("nome", ""))
    except Exception:
        pass

async def _loop_disparos_3x_dia():
    await _asyncio.sleep(20)
    while True:
        try:
            ag = _dt.datetime.utcnow() - _dt.timedelta(hours=3)
            hhmm, hoje = ag.strftime("%H:%M"), ag.strftime("%Y-%m-%d")
            if hhmm in _HORARIOS_3X and _DISPAROS_3X_FEITO.get(hhmm) != hoje:
                _DISPAROS_3X_FEITO[hhmm] = hoje
                _asyncio.create_task(_executar_rotina_3x())
        except Exception:
            pass
        await _asyncio.sleep(40)

@app.on_event("startup")
async def _iniciar_rotina_3x():
    _asyncio.create_task(_loop_disparos_3x_dia())

