"""
00_referencias.py — Monta, uma única vez, as tabelas de referência da plataforma (data/ref/).
Roda no computador do LADRI (precisa do geopandas: pip install geopandas); o resultado vai para o repositório.

  python 00_referencias.py                 # tudo o que ainda não existe
  python 00_referencias.py --refazer focos # refaz uma etapa (malhas|locais|normais|focos|agua|sinisa)

Etapas:
  malhas  IBGE (estados, regiões imediatas, mesorregiões e municípios) e Natural Earth (mundo) -> data/raw/geo/
  locais  municípios, regiões imediatas (com centroide) e mesorregiões -> data/ref/*.csv
  normais NASA POWER, normais climatológicas 1991–2020 (chuva e temperatura) por região imediata e
          pelos pontos extras de data/ref/pontos_extras.csv (sempre completa os que faltarem)
  focos   INPE, focos de queimada do satélite de referência (AQUA_M-T): 2003–2025 (arquivos anuais)
          e o ano corrente (arquivos mensais) -> data/ref/focos_*.csv
  agua    ANA, Atlas Águas (2021): segurança hídrica do abastecimento urbano, mananciais e sistemas de
          cada município -> data/ref/atlas_aguas.csv (retrato de 2020/2021; a ANA não prevê atualização)
  sinisa  Ministério das Cidades, SINISA (ano de referência 2023): atendimento com rede de água, perdas e
          rodízios ou racionamentos de cada município -> data/ref/sinisa_agua.csv (atualizar a cada edição)
"""
from __future__ import annotations

import argparse
import io
import json
import zipfile
from concurrent.futures import ThreadPoolExecutor

import geopandas as gpd
import pandas as pd

from clima_comum import RAW, REF, UF_POR_NOME, agora, baixar, chave, pontos_clima

GEO = RAW / "geo"
IBGE = "https://servicodados.ibge.gov.br/api"
INPE = "https://dataserver-coids.inpe.br/queimadas/queimadas/focos/csv"
SAT_REF = "AQUA_M-T"


# ---------------------------------------------------------------- malhas
def malhas() -> None:
    """Baixa as malhas do IBGE (estados, regiões imediatas, mesorregiões e municípios) e o mapa-múndi (Natural Earth)."""
    fmt = "formato=application/vnd.geo+json&qualidade=minima"
    for nome, intra in [("br_uf", "UF"), ("br_imediatas", "regiao-imediata"), ("br_meso", "mesorregiao"),
                        ("br_municipios", "municipio")]:
        baixar(f"{IBGE}/v3/malhas/paises/BR?intrarregiao={intra}&{fmt}", GEO / f"{nome}.geojson", cache=True, timeout=180)
    baixar("https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/ne_110m_admin_0_countries.geojson",
           GEO / "mundo.geojson", cache=True)
    print("Malhas: ok")


# ---------------------------------------------------------------- locais
def locais() -> None:
    """Monta as tabelas de lugares a partir da API de localidades do IBGE:
    municipios.csv (município -> estado, região imediata, mesorregião), regioes_imediatas.csv (com o
    ponto representativo usado nas consultas de clima) e mesorregioes.csv (para ligar os avisos do INMET)."""
    muns = json.loads(baixar(f"{IBGE}/v1/localidades/municipios", GEO / "ibge_municipios.json", cache=True))
    imeds = json.loads(baixar(f"{IBGE}/v1/localidades/regioes-imediatas", GEO / "ibge_imediatas.json", cache=True))
    mesos = json.loads(baixar(f"{IBGE}/v1/localidades/mesorregioes", GEO / "ibge_meso.json", cache=True))

    linhas = []
    for m in muns:
        ri = m.get("regiao-imediata") or {}
        mi = m.get("microrregiao") or {}
        me = mi.get("mesorregiao") or {}
        uf = (ri.get("regiao-intermediaria") or {}).get("UF") or me.get("UF") or {}
        linhas.append({"ibge": str(m["id"]), "nome": m["nome"], "uf": uf.get("sigla"),
                       "imediata": str(ri.get("id", "")), "meso": str(me.get("id", "")) or None})
    mun = pd.DataFrame(linhas)
    REF.mkdir(parents=True, exist_ok=True)
    mun.to_csv(REF / "municipios.csv", index=False)

    ri = pd.DataFrame([{"id": str(x["id"]), "nome": x["nome"], "uf": x["regiao-intermediaria"]["UF"]["sigla"]} for x in imeds])
    geo = gpd.read_file(GEO / "br_imediatas.geojson").rename(columns={"codarea": "id"})
    pt = geo.geometry.representative_point()
    geo["lon"], geo["lat"] = pt.x.round(3), pt.y.round(3)
    ri = ri.merge(geo[["id", "lat", "lon"]], on="id", how="left")
    ri["n_mun"] = ri.id.map(mun.imediata.value_counts()).fillna(0).astype(int)
    faltam = ri[ri.lat.isna()]
    if len(faltam):
        print("Regiões imediatas sem geometria:", faltam.nome.tolist())
    ri.sort_values("id").to_csv(REF / "regioes_imediatas.csv", index=False)

    me = pd.DataFrame([{"id": str(x["id"]), "nome": x["nome"], "uf": x["UF"]["sigla"]} for x in mesos])
    me["chave"] = me.nome.map(chave)
    me.sort_values("id").to_csv(REF / "mesorregioes.csv", index=False)
    print(f"Locais: {len(mun)} municípios, {len(ri)} regiões imediatas, {len(me)} mesorregiões")


# ---------------------------------------------------------------- normais
POWER_CLIM = "https://power.larc.nasa.gov/api/temporal/climatology/point"
MESES = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]


def _normal(linha) -> list[dict]:
    """Normais mensais 1991–2020 de chuva (mm/dia) e temperatura (°C) de uma região imediata."""
    p = {"parameters": "PRECTOTCORR,T2M", "community": "AG", "longitude": linha.lon, "latitude": linha.lat,
         "start": 1991, "end": 2020, "format": "JSON"}
    d = json.loads(baixar(POWER_CLIM, params=p, timeout=120))["properties"]["parameter"]
    return [{"id": linha.id, "var": var, **{f"m{i + 1}": d[var][m] for i, m in enumerate(MESES)}}
            for var in ("PRECTOTCORR", "T2M")]


def normais(so_faltantes: bool = False) -> None:
    """Grava normais_power.csv: a régua de comparação (1991–2020) de cada uma das 510 regiões imediatas e
    dos pontos extras (data/ref/pontos_extras.csv). Vem do mesmo produto (NASA POWER) dos dados diários,
    para a comparação ser coerente. Com so_faltantes, calcula só os pontos que ainda não estão no arquivo
    (por exemplo, um ponto extra novo) e mantém os demais."""
    pontos = pontos_clima()
    arq = REF / "normais_power.csv"
    antigas = pd.read_csv(arq, dtype={"id": str}) if so_faltantes and arq.exists() else pd.DataFrame(columns=["id"])
    pontos = pontos[~pontos.id.isin(set(antigas.id))]
    if pontos.empty:
        print("Normais NASA POWER 1991–2020: nada a completar")
        return
    with ThreadPoolExecutor(max_workers=4) as pool:
        res = list(pool.map(_normal, pontos.itertuples()))
    novas = pd.DataFrame([x for lst in res for x in lst])
    df = pd.concat([antigas, novas], ignore_index=True) if len(antigas) else novas
    df.to_csv(arq, index=False)
    print(f"Normais NASA POWER 1991–2020: {novas.id.nunique()} pontos calculados, {df.id.nunique()} no arquivo")


# ---------------------------------------------------------------- focos
def _uf(nome) -> str | None:
    """Sigla do estado a partir do nome por extenso usado pelo INPE (ex.: "PARÁ" -> "PA")."""
    return UF_POR_NOME.get(chave(nome))


def _ler_csv(conteudo: bytes, **kw) -> pd.DataFrame:
    """Lê um CSV do INPE, que pode vir em UTF-8 ou Latin-1."""
    for enc in ("utf-8", "latin-1"):
        try:
            return pd.read_csv(io.BytesIO(conteudo), encoding=enc, **kw)
        except UnicodeDecodeError:
            continue
    raise ValueError("codificação desconhecida")


def focos() -> None:
    """Histórico de focos de queimada do satélite de referência do INPE (AQUA_M-T, o das séries oficiais):
    focos_hist_mensal.csv e focos_hist_diario_br.csv (2003 até o ano passado, arquivos anuais) e
    focos_ref_diario.csv (ano corrente, arquivos mensais; depois o 02_tratamento.py o atualiza todo dia)."""
    ano_atual = agora().year
    mensal, diario = [], []
    for ano in range(2003, ano_atual):
        try:
            z = zipfile.ZipFile(io.BytesIO(baixar(f"{INPE}/anual/Brasil_sat_ref/focos_br_ref_{ano}.zip", timeout=300)))
        except RuntimeError as erro:
            print("  sem arquivo anual:", ano, erro)
            continue
        d = _ler_csv(z.read(z.namelist()[0]), usecols=["data_pas", "estado", "bioma"])
        dt = pd.to_datetime(d.data_pas)
        d["data"], d["ano"], d["mes"] = dt.dt.date, dt.dt.year, dt.dt.month
        d["uf"] = d.estado.map(_uf)
        mensal.append(d.groupby(["ano", "mes", "uf", "bioma"], dropna=False).size().rename("n"))
        diario.append(d.groupby("data").size().rename("n"))
        print(f"  {ano}: {len(d):,} focos (sem UF: {d.uf.isna().sum()})")
    pd.concat(mensal).reset_index().to_csv(REF / "focos_hist_mensal.csv", index=False)
    pd.concat(diario).reset_index().to_csv(REF / "focos_hist_diario_br.csv", index=False)

    # Ano corrente: arquivos mensais (todos os satélites), filtrando o satélite de referência
    partes = []
    for mes in range(1, agora().month + 1):
        url = f"{INPE}/mensal/Brasil/focos_mensal_br_{ano_atual}{mes:02d}.csv"
        d = _ler_csv(baixar(url, timeout=600), usecols=["data_hora_gmt", "satelite", "estado", "bioma"])
        d = d[d.satelite == SAT_REF]
        d["data"] = pd.to_datetime(d.data_hora_gmt).dt.date
        d["uf"] = d.estado.map(_uf)
        partes.append(d.groupby(["data", "uf", "bioma"], dropna=False).size().rename("n"))
        print(f"  {ano_atual}-{mes:02d}: {len(d):,} focos do satélite de referência")
    pd.concat(partes).reset_index().to_csv(REF / "focos_ref_diario.csv", index=False)
    print("Focos: ok")


# ---------------------------------------------------------------- água (ANA)
ATLAS = "https://metadados.snirh.gov.br/geonetwork/srv/api/records/d77a2d01-0578-4c71-a57e-87f5c565aacf/attachments"
NIVEL_ISH = {"Mínima": 1, "Baixa": 2, "Média": 3, "Alta": 4, "Máxima": 5}


def _planilha_atlas(nome: str, **kw) -> pd.DataFrame:
    """Lê uma planilha do Atlas Águas (o cabeçalho está na 3ª linha) com o código do IBGE como texto."""
    conteudo = baixar(f"{ATLAS}/{nome}", RAW / "agua" / nome, cache=True, timeout=180)
    d = pd.read_excel(io.BytesIO(conteudo), header=2, dtype=str, **kw)
    d.columns = [" ".join(str(c).split()) for c in d.columns]
    d = d.rename(columns={"Código IBGE": "ibge"}).dropna(subset=["ibge"])
    return d[d.ibge.str.fullmatch(r"\d{7}")]


def agua() -> None:
    """ANA, Atlas Águas (2021): índice de segurança hídrica do abastecimento urbano (ISH-U) e os mananciais
    e sistemas de cada município. Acesso livre com citação da fonte (catálogo de metadados do SNIRH)."""
    ind = _planilha_atlas("AtlasAguas_Indicadores_SegurancaHidrica.xlsx", sheet_name="Indicadores_ISH_metadados")
    man = _planilha_atlas("AtlasAguas_MananciaisSistemas.xlsx")
    ish = "Índice de Segurança Hídrica do Abastecimento Urbano (ISH-U)"
    sem_traco = lambda v: None if pd.isna(v) or str(v).strip() in ("", "-") else " ".join(str(v).split())   # noqa: E731
    manancial = {"Manancial Não Vulnerável": "Não vulnerável", "Manancial com Baixa Vulnerabilidade": "Baixa vulnerabilidade",
                 "Manancial com Média Vulnerabilidade": "Média vulnerabilidade",
                 "Manancial com Alta Vulnerabilidade": "Alta vulnerabilidade"}
    sistema = {"satisfatório": "Satisfatório", "adequação do sistema": "Precisa de adequação",
               "ampliação do sistema": "Precisa de ampliação"}
    t = pd.DataFrame({
        "ibge": ind.ibge,
        "ish": ind[ish].map(NIVEL_ISH),
        "manancial": ind["Classificação Manancial"].map(sem_traco).map(manancial),
        "sistema": ind["Classificação Sistema Produtor"].map(sem_traco).str.lower().map(sistema),
        "cobertura": pd.to_numeric(ind["Cobertura"], errors="coerce").round(1),
    }).merge(pd.DataFrame({
        "ibge": man.ibge,
        "operador": man["Operador Oficial"].map(sem_traco),
        "tipo_operador": man["Tipo Operador"].map(sem_traco),
        "sistemas": man["Sistema(s) Produtor(es)"].map(sem_traco),
        "mananciais": man["Manancial(is) de Abastecimento"].map(sem_traco),
        "tipo_manancial": man["Tipo Manancial(is)"].map(sem_traco),
    }), on="ibge", how="outer")
    if len(t) < 5500 or t.ish.isna().sum() > 10:
        raise RuntimeError(f"Atlas Águas inesperado: {len(t)} municípios, {t.ish.isna().sum()} sem ISH-U")
    t["ish"] = t.ish.astype("Int64")
    t.sort_values("ibge").to_csv(REF / "atlas_aguas.csv", index=False)
    print(f"Atlas Águas: {len(t)} municípios")


# ---------------------------------------------------------------- serviço de água (SINISA)
SINISA = ("https://www.gov.br/cidades/pt-br/acesso-a-informacao/acoes-e-programas/saneamento/sinisa/arquivos/"
          "SINISA_Resultados_Ref2023.zip")
# Motivos de rodízio que dizem algo por si; "Outro" e "Consultar dado por prestador" ficam de fora
MOTIVO_RODIZIO = {"Baixa disponibilidade do manancial": "Pouca água no manancial",
                  "Insuficiência de sistema de produção": "Produção insuficiente",
                  "Insuficiência de sistema de distribuição": "Rede de distribuição insuficiente"}


def _aba_sinisa(arquivo: zipfile.ZipFile, trecho: str, aba: str) -> pd.DataFrame:
    """Lê uma aba das planilhas do SINISA (base municipal). A linha de códigos (cod_IBGE, IAG0001…)
    vira o cabeçalho; os textos como "Não Calc.- Div/0" (indicador não calculado) viram vazio depois."""
    nome = next(n for n in arquivo.namelist() if "Base Municipal" in n and trecho in n)
    bruto = pd.read_excel(io.BytesIO(arquivo.read(nome)), sheet_name=aba, header=None, dtype=object)
    linha = bruto.index[bruto.iloc[:, 0] == "cod_IBGE"][0]
    d = bruto.iloc[linha + 1:].set_axis([str(c).strip() for c in bruto.iloc[linha]], axis=1)
    d = d[d.cod_IBGE.notna()].copy()
    d["ibge"] = d.cod_IBGE.astype(int).astype(str)
    if d.ibge.duplicated().any():
        raise RuntimeError(f"SINISA, {aba}: município repetido na base municipal")
    return d.set_index("ibge")


def sinisa() -> None:
    """Ministério das Cidades, SINISA (ano de referência 2023, a edição mais recente com planilhas):
    atendimento com rede de água, perdas na distribuição e rodízios ou racionamentos do ano, por
    município (base municipal, que soma os prestadores de cada cidade). Conteúdo do gov.br sob a
    licença Creative Commons Atribuição-SemDerivações 3.0: os valores entram sem alteração, com a fonte."""
    conteudo = baixar(SINISA, RAW / "agua" / "SINISA_Resultados_Ref2023.zip", cache=True, timeout=300)
    arq = zipfile.ZipFile(io.BytesIO(conteudo))
    atend = _aba_sinisa(arq, "_Indicadores_", "Atendimento")
    oper = _aba_sinisa(arq, "_Indicadores_", "Estruturais e Operacionais")
    tec = _aba_sinisa(arq, "Gestao Tecnica", "Gestão Técnica de Água")
    num = lambda s: pd.to_numeric(s, errors="coerce")   # noqa: E731
    t = pd.DataFrame({
        "atend_total": num(atend.IAG0001),        # % da população com rede de água
        "atend_urbano": num(atend.IAG0002),       # % da população urbana com rede de água
        # % da água produzida perdida na distribuição; valor negativo (consumo informado maior que o
        # volume produzido, 19 municípios em 2023) é erro de declaração e fica vazio
        "perdas": num(oper.IAG2013).where(lambda s: s.between(0, 100)),
        "rodizios": pd.to_numeric(tec.GTA3003, errors="coerce").astype("Int64"),  # interrupções sistemáticas
        "motivo_rodizio": tec.GTA3004.map(MOTIVO_RODIZIO),
        "prestador": atend.CAD0005.map(lambda v: " ".join(str(v).split()) if pd.notna(v) else None),
    })
    t.index.name = "ibge"
    t.loc[t.rodizios.fillna(0) == 0, "motivo_rodizio"] = None
    if len(t) < 5000 or t.atend_total.isna().sum() > 100:
        raise RuntimeError(f"SINISA inesperado: {len(t)} municípios, {t.atend_total.isna().sum()} sem atendimento")
    t.sort_index().to_csv(REF / "sinisa_agua.csv")
    print(f"SINISA: {len(t)} municípios")


# Cada etapa e o arquivo que indica que ela já foi feita (só roda de novo com --refazer)
ETAPAS = {"malhas": (malhas, GEO / "br_municipios.geojson"), "locais": (locais, REF / "mesorregioes.csv"),
          "normais": (normais, REF / "normais_power.csv"), "focos": (focos, REF / "focos_ref_diario.csv"),
          "agua": (agua, REF / "atlas_aguas.csv"), "sinisa": (sinisa, REF / "sinisa_agua.csv")}

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Tabelas de referência da plataforma El Niño.")
    ap.add_argument("--refazer", nargs="*", default=[], choices=list(ETAPAS))
    args = ap.parse_args()
    for nome, (fn, marca) in ETAPAS.items():
        if nome in args.refazer or not marca.exists():
            print(f"== {nome}")
            fn()
        else:
            print(f"== {nome}: já existe ({marca.relative_to(REF.parent.parent)})")
    if (REF / "normais_power.csv").exists():   # um ponto extra novo só precisa da normal dele
        print("== normais de pontos novos")
        normais(so_faltantes=True)
