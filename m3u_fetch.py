import os
import urllib.parse
import urllib.request
import urllib.error

PROXY_URL = os.environ.get("M3U_PROXY_URL", "").rstrip("/")
PROXY_TOKEN = os.environ.get("M3U_PROXY_TOKEN", "")
UA = "VLC/3.0.20 LibVLC/3.0.20"


def abrir_m3u(url, timeout=120):
    """Retorna resposta iteravel (stream). Tenta via proxy OVH; fallback direto."""
    erros = []
    if PROXY_URL and PROXY_TOKEN:
        try:
            purl = PROXY_URL + "/m3u-proxy?" + urllib.parse.urlencode({"url": url})
            req = urllib.request.Request(
                purl, headers={"X-Proxy-Token": PROXY_TOKEN, "User-Agent": UA}
            )
            return urllib.request.urlopen(req, timeout=timeout)
        except Exception as e:
            erros.append("proxy: %s" % e)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
        return urllib.request.urlopen(req, timeout=timeout)
    except Exception as e:
        erros.append("direto: %s" % e)
    raise RuntimeError(" | ".join(erros))


def baixar_m3u(url, timeout=120):
    with abrir_m3u(url, timeout) as r:
        return r.read().decode("utf-8", errors="replace")
