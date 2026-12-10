"""
01_coleta.py — Baixa as fontes abertas para data/raw/ (roda no GitHub Actions, ou à mão).

  python 01_coleta.py                      # todas as fontes
  python 01_coleta.py --fonte avisos focos # só algumas
  python 01_coleta.py --gdelt-horas 72     # carga inicial das notícias (padrão: 3 horas)
  python 01_coleta.py --plano [--completo] # só diz o que está na hora de atualizar (usado pelo GitHub Actions)

Fontes:
  enso      NOAA/CPC: índice ONI, regiões Niño semana a semana e boletim mensal (ENSO Diagnostic Discussion)
  pacifico  NOAA OISST (via PSL): mapa da anomalia da temperatura do mar no Pacífico (fundo do cabeçalho)
  clima     NASA POWER: chuva e temperatura diárias (últimos 125 dias) em cada região imediata do IBGE
  previsao  Open-Meteo: previsão de 7 dias nos mesmos pontos
  avisos    INMET: avisos meteorológicos em vigor (RSS oficial)
  focos     INPE: focos de queimada dos últimos 3 dias (todos os satélites)
  mundo     GDACS (desastres) e Copernicus Climate Pulse (temperatura média global diária, ERA5)
  swic      OMM, Severe Weather Information Centre: avisos meteorológicos oficiais de cada país
  noticias  GDELT (manchetes de veículos brasileiros) e RSS oficiais (Agência Brasil, ONU News, Cemaden)
  seca      Cemaden: Índice Integrado de Seca (IIS) de cada município, publicado uma vez por mês (planilha)

Boas práticas com as fontes: identificação honesta (User-Agent do LADRI) e os intervalos que os
robots.txt pedem (GDACS: 1 acesso por minuto e só entre 04h00 e 06h45 UTC; Agência Brasil: 10 s).
Uma fonte que falha não interrompe as outras: o 02_tratamento.py mantém os dados anteriores dela.
"""
from __future__ import annotations

import argparse
import csv
import html
import io
import json
import re
import time
import traceback
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pandas as pd

from clima_comum import RAW, RX_TEMAS, SAIDA, agora, baixar, gravar_json, ler_json, pontos_clima

csv.field_size_limit(2**31 - 1)   # campos do GDELT podem ser muito longos

CPC = "https://www.cpc.ncep.noaa.gov"
INPE_DIARIO = "https://dataserver-coids.inpe.br/queimadas/queimadas/focos/csv/diario/Brasil"
GDACS = "https://www.gdacs.org/gdacsapi/api/events/geteventlist/SEARCH"
GDELT = "https://data.gdeltproject.org/gdeltv2"
GDELT_HORAS = 3   # execuções a cada hora: 3 horas de janela cobrem atrasos e uma rodada perdida


def _regioes() -> pd.DataFrame:
    """Os pontos das consultas de clima: as 510 regiões imediatas do IBGE e os pontos extras
    (data/ref/pontos_extras.csv, como Fernando de Noronha)."""
    return pontos_clima()


# ---------------------------------------------------------------- El Niño
def enso() -> None:
    """NOAA/CPC: índice ONI desde 1950, regiões Niño semana a semana e a página do boletim mensal."""
    baixar(f"{CPC}/data/indices/oni.ascii.txt", RAW / "enso" / "oni.txt")
    baixar(f"{CPC}/data/indices/wksst9120.for", RAW / "enso" / "semanal.txt")
    baixar(f"{CPC}/products/analysis_monitoring/enso_advisory/ensodisc.shtml", RAW / "enso" / "discussao.html")


def pacifico() -> None:
    """NOAA OISST (via NOAA PSL): anomalia da temperatura do mar do dia mais recente no Pacífico tropical,
    na grade original de 0,25° (40°S a 40°N, 100°E a 60°W; o tratamento tira a média de cada bloco de 1°).
    É o fundo do cabeçalho do site. Os arquivos do PSL são anuais; no começo de janeiro, antes do
    primeiro dia do ano novo, usa o arquivo do ano anterior."""
    for ano in (agora().year, agora().year - 1):
        base = f"https://psl.noaa.gov/thredds/dodsC/Datasets/noaa.oisst.v2.highres/sst.day.anom.{ano}.nc"
        try:
            n = int(re.search(r"time = (\d+)", baixar(f"{base}.dds", timeout=60).decode()).group(1))
        except (RuntimeError, AttributeError):
            continue
        if n:
            # Índices da grade de 0,25°: latitude 200..519 (40°S a 40°N), longitude 400..1199 (100°E a 300°E)
            baixar(f"{base}.ascii?anom[{n - 1}][200:1:519][400:1:1199],time[{n - 1}]", RAW / "pacifico.txt", timeout=300)
            return
    raise RuntimeError("OISST: nenhum arquivo com dados")


# ---------------------------------------------------------------- Brasil: clima, previsão, avisos, queimadas
def clima() -> None:
    """NASA POWER, últimos 125 dias de chuva e temperatura por região imediata (mesmo produto, MERRA-2,
    das normais 1991–2020 em data/ref/normais_power.csv). Quem falhar é tentado de novo, mais devagar,
    porque o NASA POWER limita acessos simultâneos."""
    hoje = agora().date()
    ini, fim = (hoje - timedelta(days=125)).strftime("%Y%m%d"), hoje.strftime("%Y%m%d")
    destino = RAW / "power"

    def baixar_regiao(reg):
        """Série diária de uma região imediata (no ponto representativo dela)."""
        p = {"parameters": "PRECTOTCORR,T2M", "community": "AG", "longitude": reg.lon, "latitude": reg.lat,
             "start": ini, "end": fim, "format": "JSON"}
        baixar("https://power.larc.nasa.gov/api/temporal/daily/point", destino / f"{reg.id}.json", params=p, timeout=120)

    regioes = list(_regioes().itertuples())
    for velho in destino.glob("*.json"):   # uma região que falhar hoje não pode ficar com dados de outro dia
        velho.unlink()
    falhas = regioes
    for rodada in range(4):
        with ThreadPoolExecutor(max_workers=max(1, 4 - rodada)) as pool:
            tarefas = {pool.submit(baixar_regiao, reg): reg for reg in falhas}
            falhas = []
            for tarefa, reg in tarefas.items():
                try:
                    tarefa.result()
                except RuntimeError:
                    falhas.append(reg)
        if not falhas:
            break
        print(f"  NASA POWER: {len(falhas)} regiões para tentar de novo")
        time.sleep(20 * (rodada + 1))
    if len(falhas) > len(regioes) * 0.1:
        raise RuntimeError(f"NASA POWER: {len(falhas)} de {len(regioes)} regiões falharam")
    print(f"  NASA POWER: {len(regioes) - len(falhas)} regiões")


def previsao() -> None:
    """Open-Meteo: previsão de 7 dias (chuva, máxima e mínima) por região imediata, em lotes de 100 pontos."""
    ri = _regioes()
    for i in range(0, len(ri), 100):
        lote = ri.iloc[i:i + 100]
        p = {"latitude": ",".join(map(str, lote.lat)), "longitude": ",".join(map(str, lote.lon)),
             "daily": "precipitation_sum,temperature_2m_max,temperature_2m_min", "timezone": "America/Sao_Paulo",
             "forecast_days": 7}
        dados = json.loads(baixar("https://api.open-meteo.com/v1/forecast", params=p, timeout=120))
        gravar_json({"ids": lote.id.tolist(), "dados": dados}, RAW / "previsao" / f"lote_{i // 100:02d}.json")


def avisos() -> None:
    """INMET: avisos meteorológicos em vigor (RSS oficial)."""
    baixar("https://apiprevmet3.inmet.gov.br/avisos/rss", RAW / "avisos.xml", timeout=120)


def focos() -> None:
    """INPE: arquivos diários de focos de queimada de hoje e dos 2 dias anteriores (todos os satélites)."""
    pasta = RAW / "focos"
    hoje = agora().date()
    dias = [hoje - timedelta(days=i) for i in range(3)]
    for d in dias:
        nome = f"focos_diario_br_{d:%Y%m%d}.csv"
        try:
            baixar(f"{INPE_DIARIO}/{nome}", pasta / nome, timeout=180)
        except RuntimeError as erro:
            if d != hoje:   # o arquivo do dia pode ainda não existir de madrugada; os anteriores, sim
                raise
            print("  ", erro)
    for velho in pasta.glob("focos_diario_br_*.csv"):
        if velho.name < f"focos_diario_br_{dias[-1]:%Y%m%d}.csv":
            velho.unlink()


# ---------------------------------------------------------------- mundo
def na_janela_gdacs(t: datetime | None = None) -> bool:
    """O robots.txt do GDACS pede visitas só entre 04h00 e 06h45 UTC. A última consulta começa até
    06h43, para terminar dentro do horário."""
    t = (t or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return 4 * 60 <= t.hour * 60 + t.minute <= 6 * 60 + 43


def mundo() -> None:
    """GDACS (eventos laranja e vermelhos dos últimos 45 dias, mais ciclones de qualquer nível) e a
    temperatura média global diária do Copernicus. O robots.txt do GDACS pede 1 acesso por minuto e
    só entre 04h00 e 06h45 UTC: fora desse horário a coleta é recusada aqui e o site mantém os dados
    anteriores."""
    def gdacs(destino: str, params: dict) -> None:
        if not na_janela_gdacs():
            raise RuntimeError("fora do horário de acesso pedido pelo GDACS (04h00–06h45 UTC)")
        baixar(GDACS, RAW / "mundo" / destino, timeout=120, tentativas=2, params=params)

    ini = (agora() - timedelta(days=45)).strftime("%Y-%m-%d")
    gdacs("gdacs.json", {"eventlist": "EQ;TC;FL;VO;DR;WF", "alertlevel": "Orange;Red", "fromdate": ini})
    time.sleep(61)
    gdacs("gdacs_tc.json", {"eventlist": "TC", "alertlevel": "Green;Orange;Red", "fromdate": ini})
    baixar("https://sites.ecmwf.int/data/climatepulse/data/series/era5_daily_series_2t_global.csv",
           RAW / "mundo" / "era5_2t_global.csv", timeout=180)


def swic() -> None:
    """OMM, Severe Weather Information Centre: avisos oficiais (padrão CAP) de mais de 130 serviços
    meteorológicos nacionais num arquivo só, e a lista de países. Livre para reutilização por outros
    sites, creditando o serviço de cada país."""
    base = "https://severeweather.wmo.int/json"
    baixar(f"{base}/wmo_all.json", RAW / "mundo" / "swic_avisos.json", timeout=120)
    time.sleep(2)
    baixar(f"{base}/wmo_member.json", RAW / "mundo" / "swic_membros.json", timeout=60)


# ---------------------------------------------------------------- seca (Cemaden)
CEMADEN_SECA = ("https://www.gov.br/cemaden/pt-br/assuntos/monitoramento/impactos-seca/"
                "monitoramento-de-seca-para-o-brasil")
MESES = {"janeiro": 1, "fevereiro": 2, "marco": 3, "março": 3, "abril": 4, "maio": 5, "junho": 6, "julho": 7,
         "agosto": 8, "setembro": 9, "outubro": 10, "novembro": 11, "dezembro": 12}


def seca() -> None:
    """Cemaden: planilha mensal do Índice Integrado de Seca (IIS) por município. A página de cada mês
    traz o link da planilha, cujo nome muda (já apareceu com o prefixo "copy_of_"); por isso o link é
    procurado na página. Só baixa a planilha (cerca de 3 MB) quando sai um mês novo; nos outros dias
    registra que o mês publicado continua o mesmo."""
    pasta = RAW / "seca"
    pasta.mkdir(parents=True, exist_ok=True)
    lista = baixar(CEMADEN_SECA, timeout=90).decode("utf-8", "replace")
    paginas = {}
    for url, mes, ano in re.findall(r'href="(https://www\.gov\.br/cemaden/[^"#?]*monitoramento-de-secas-e-impactos-no-brasil'
                                    r'-2013-([a-zç]+)-(\d{4}))"', lista):
        if mes in MESES:
            paginas[f"{ano}-{MESES[mes]:02d}"] = url
    if not paginas:
        raise RuntimeError("nenhuma página mensal encontrada na lista do Cemaden")
    mes = max(paginas)
    publicado = SAIDA / "seca.json"
    if publicado.exists() and ler_json(publicado).get("mes") == mes:
        gravar_json({"mes": mes, "pagina": paginas[mes], "novo": False}, pasta / "meta.json", compacto=False)
        print(f"   {mes}: mesmo mês já publicado")
        return
    pag = baixar(paginas[mes], timeout=90).decode("utf-8", "replace")
    a, m = mes.split("-")
    links = sorted(set(re.findall(rf'href="([^"]*?/(?:copy_of_)?IIS_Brasil_{a}_{m}\.xlsx)(?:/view)?"', pag)),
                   key=lambda u: "copy_of_" in u)   # o arquivo sem "copy_of_" primeiro
    if not links:
        raise RuntimeError(f"planilha do IIS de {mes} não encontrada em {paginas[mes]}")
    url = links[0] if links[0].startswith("http") else "https://www.gov.br" + links[0]
    conteudo = baixar(url + "/@@download/file", pasta / "iis.xlsx", timeout=180)
    if not conteudo.startswith(b"PK"):
        raise RuntimeError(f"o arquivo baixado de {url} não é uma planilha")
    gravar_json({"mes": mes, "pagina": paginas[mes], "planilha": url, "novo": True}, pasta / "meta.json", compacto=False)
    print(f"   {mes}: planilha nova ({len(conteudo) / 1e6:.1f} MB)")


# ---------------------------------------------------------------- notícias
# RSS oficiais de publicadores que autorizam a reprodução com indicação da fonte. (O Google Notícias
# não é usado: os termos dele proíbem exibir o conteúdo publicamente e o robots.txt bloqueia o RSS.)
FEEDS = {
    # Agência Brasil (EBC): "Reprodução autorizada mediante indicação da fonte"; robots.txt pede 10 s entre acessos
    "agencia_brasil_ultimas": "https://agenciabrasil.ebc.com.br/rss/ultimasnoticias/feed.xml",
    "agencia_brasil_meio_ambiente": "https://agenciabrasil.ebc.com.br/rss/meio-ambiente/feed.xml",
    "agencia_brasil_geral": "https://agenciabrasil.ebc.com.br/rss/geral/feed.xml",
    # ONU News em português, tema mudança climática (atribuição e link para a notícia original)
    "onu_news_clima": "https://news.un.org/feed/subscribe/pt/news/topic/climate-change/feed/rss.xml",
    # Cemaden (gov.br, licença CC BY-ND 3.0)
    "cemaden": "https://www.gov.br/cemaden/pt-br/assuntos/noticias-cemaden/RSS",
}
DOMINIOS_FORA = (".pt", ".ao", ".mz", ".cv", ".gw", ".st", ".tl", ".mo")   # países lusófonos fora do Brasil


def _gdelt_arquivo(url: str) -> list[dict]:
    """Lê um arquivo GKG "translingual" de 15 minutos do GDELT e devolve só as notícias em português,
    de veículos brasileiros (ou que citam o Brasil), cuja manchete trata de clima ou desastres."""
    z = zipfile.ZipFile(io.BytesIO(baixar(url, timeout=180, tentativas=2)))
    saida = []
    with z.open(z.namelist()[0]) as f:
        for row in csv.reader(io.TextIOWrapper(f, encoding="utf-8", errors="replace"), delimiter="\t"):
            # Colunas do GKG 2.1: 1 data, 3 domínio, 4 link, 9/10 locais, 25 idioma de origem, 26 extras (título)
            if len(row) < 27 or "srclc:por" not in (row[25] or ""):
                continue
            dominio, link, locais = row[3].lower(), row[4], row[10] or row[9]
            if dominio.endswith(DOMINIOS_FORA) or not (dominio.endswith(".br") or "#BR" in locais):
                continue
            m = re.search(r"<PAGE_TITLE>(.*?)</PAGE_TITLE>", row[26] or "")
            titulo = " ".join(html.unescape(m.group(1)).split()) if m else ""
            if titulo and any(rx.search(titulo) for rx in RX_TEMAS.values()):
                saida.append({"titulo": titulo, "link": link, "dominio": dominio, "data": row[1]})
    return saida


def gdelt(horas: int) -> list[dict]:
    """GDELT Project (uso livre, com citação e link): lê os arquivos de 15 minutos das últimas `horas`,
    como o GDELT recomenda para uso automatizado (a API dele aceita só 1 consulta a cada 5 s)."""
    ultimo = baixar(f"{GDELT}/lastupdate-translation.txt", timeout=60).decode()
    fim = datetime.strptime(re.search(r"/(\d{14})\.translation\.gkg", ultimo).group(1), "%Y%m%d%H%M%S")
    itens, falhas, n = [], 0, horas * 4 + 1
    for i in range(n):
        t = fim - timedelta(minutes=15 * i)
        try:
            itens += _gdelt_arquivo(f"{GDELT}/{t:%Y%m%d%H%M%S}.translation.gkg.csv.zip")
        except (RuntimeError, zipfile.BadZipFile):
            falhas += 1   # o índice anuncia arquivos alguns minutos antes de eles existirem
        time.sleep(1)
        if i and i % 48 == 0:
            print(f"  GDELT: {i}/{n} arquivos lidos, {len(itens)} manchetes até agora")
    print(f"  GDELT: {len(itens)} manchetes em {horas} h ({falhas} arquivos indisponíveis)")
    if falhas > n // 2:
        raise RuntimeError(f"GDELT: {falhas} arquivos indisponíveis")
    return itens


def noticias(horas: int = GDELT_HORAS) -> None:
    """Manchetes do GDELT e dos RSS oficiais. Sem o GDELT, seguem os RSS; só falha se tudo falhar."""
    pasta = RAW / "noticias"
    for velho in [*pasta.glob("*.xml"), *pasta.glob("*.json")]:   # não deixa arquivos antigos para o tratamento
        velho.unlink()
    try:
        gravar_json(gdelt(horas), pasta / "gdelt.json")
    except Exception as erro:  # noqa: BLE001
        print("  GDELT indisponível:", erro)
    erros = []
    for i, (nome, url) in enumerate(FEEDS.items()):
        if i:
            time.sleep(11)
        try:
            baixar(url, pasta / f"{nome}.xml", timeout=60, tentativas=2)
        except RuntimeError as erro:
            erros.append(str(erro))
    if len(erros) == len(FEEDS):
        raise RuntimeError("; ".join(erros))
    for e in erros:
        print("  ", e)


# ---------------------------------------------------------------- agenda
# O GitHub não garante o horário das execuções agendadas: em horários de muito uso ele atrasa ou pula
# execuções (de 12 a 15/11/2026 rodaram de 2 a 5 das 24 agendadas por dia). Por isso a rotina tenta
# rodar a cada 15 minutos e cada execução decide o que buscar pela idade dos dados já publicados.
ORDEM_BLOCOS = ["enso", "pacifico", "clima", "focos", "avisos", "mundo", "swic", "noticias", "seca"]   # a do 02_tratamento
FONTES_DO_BLOCO = {"clima": ["clima", "previsao"]}   # os demais blocos usam a fonte de mesmo nome
DIARIOS = {"pacifico", "clima", "mundo", "seca"}       # conferidas uma vez por dia (a seca do Cemaden sai uma vez por mês)
INTERVALO = {"avisos": timedelta(minutes=50), "swic": timedelta(minutes=50), "noticias": timedelta(minutes=50),
             "focos": timedelta(hours=5, minutes=50),
             # o NOAA publica o Niño semanal às segundas e o ONI no início do mês, em horário dos EUA: conferir
             # a cada 6 horas (arquivos pequenos) põe o valor novo no site no mesmo dia
             "enso": timedelta(hours=5, minutes=50)}
REPETIR_DIARIO = timedelta(minutes=55)   # um bloco diário que falhou é tentado de novo depois desse intervalo


def plano(completo: bool = False, t: datetime | None = None) -> list[str]:
    """Blocos que estão na hora de atualizar, pela última tentativa de cada um (docs/dados/atualizacao.json):
    - avisos do INMET e da OMM e notícias: a cada hora;  focos do INPE e índices do El Niño: a cada 6 horas;
    - Pacífico, chuva e temperatura, e a seca do Cemaden (que sai uma vez por mês): uma vez por dia, a partir
      das 04h UTC (01h em Brasília);
    - mundo: uma vez por dia, dentro do horário que o GDACS pede.
    completo=True (execução manual ou envio de código): todos, menos o mundo fora do horário do GDACS."""
    t = (t or datetime.now(timezone.utc)).astimezone(timezone.utc)
    arq = SAIDA / "atualizacao.json"
    at = ler_json(arq) if arq.exists() else {}

    def quando(bloco: str, campo: str) -> datetime:
        """Data (UTC) do campo pedido do bloco; sem registro, uma data muito antiga."""
        txt = at.get(bloco, {}).get(campo) or at.get(bloco, {}).get("atualizado")
        return datetime.fromisoformat(txt).astimezone(timezone.utc) if txt else datetime.min.replace(tzinfo=timezone.utc)

    corte = t.replace(hour=4, minute=0, second=0, microsecond=0)   # início do "dia" das fontes diárias
    if t < corte:
        corte -= timedelta(days=1)
    escolhidos = []
    for b in ORDEM_BLOCOS:
        if b == "mundo" and not na_janela_gdacs(t):
            continue
        if completo:
            escolhidos.append(b)
        elif b in DIARIOS:
            if quando(b, "atualizado") < corte and t - quando(b, "tentado") >= REPETIR_DIARIO:
                escolhidos.append(b)
        elif t - quando(b, "tentado") >= INTERVALO[b]:
            escolhidos.append(b)
    return escolhidos


# ---------------------------------------------------------------- execução
FONTES = {"enso": enso, "pacifico": pacifico, "clima": clima, "previsao": previsao, "avisos": avisos, "focos": focos, "mundo": mundo,
          "swic": swic, "noticias": noticias, "seca": seca}


def main(fontes: list[str], gdelt_horas: int = GDELT_HORAS) -> None:
    """Coleta cada fonte pedida e registra em data/raw/status_coleta.json se ela funcionou.
    Uma fonte fora do ar não interrompe as outras."""
    arq = RAW / "status_coleta.json"
    status = ler_json(arq) if arq.exists() else {}
    for nome in fontes:
        print(f"== {nome}")
        try:
            FONTES[nome](gdelt_horas) if nome == "noticias" else FONTES[nome]()
            status[nome] = {"ok": True, "quando": agora().isoformat(timespec="minutes")}
        except Exception as erro:  # noqa: BLE001
            traceback.print_exc()
            status[nome] = {"ok": False, "quando": agora().isoformat(timespec="minutes"), "erro": str(erro)[:300]}
    gravar_json(status, arq, compacto=False)
    falhas = [k for k in fontes if not status[k]["ok"]]
    print("Coleta concluída." + (f" Falharam: {', '.join(falhas)}" if falhas else ""))


def _horas_validas(v: str) -> int:
    """Aceita só um número inteiro de 1 a 336 (14 dias) no --gdelt-horas."""
    if not v.isdigit() or not 1 <= int(v) <= 336:
        raise argparse.ArgumentTypeError("use um número inteiro de 1 a 336")
    return int(v)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Coleta das fontes do Monitor El Niño.")
    ap.add_argument("--fonte", nargs="*", default=list(FONTES), choices=list(FONTES))
    ap.add_argument("--gdelt-horas", type=_horas_validas, default=GDELT_HORAS, metavar="1-336",
                    help="horas de notícias do GDELT a ler (padrão 3; na carga inicial, 72)")
    ap.add_argument("--plano", action="store_true",
                    help="não coleta: escreve as fontes e os blocos que estão na hora (formato do GitHub Actions)")
    ap.add_argument("--completo", action="store_true", help="com --plano: todos os blocos")
    args = ap.parse_args()
    if args.plano:
        blocos = plano(args.completo)
        fontes = [f for b in blocos for f in FONTES_DO_BLOCO.get(b, [b])]
        print(f"fontes={' '.join(fontes)}")
        print(f"blocos={' '.join(blocos)}")
    else:
        main(args.fonte, args.gdelt_horas)
