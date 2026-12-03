"""Interface web (Streamlit) do projeto: escolher o destino e ver a melhor rota a partir da loja.

Rodar a partir da raiz do projeto:
    streamlit run src/app.py

Reaproveita os dados gerados pelo grupo em data/ e as constantes de config.py. A rota é calculada
pelo Dijkstra do grupo (dijkstra.py) sobre o grafo com pesos de grafo.py.
"""
import math
import threading
from collections import OrderedDict

import folium
from folium import plugins
import pandas as pd
import streamlit as st
import streamlit_folium
from streamlit_folium import st_folium

import grafo
from config import (ARESTAS_CASAS_CSV, ARESTAS_CSV, CASAS_CSV, LAT_MAX, LAT_MIN, LOJA_ID, LOJA_NOME, LOJA_NUMERO,
                    LOJA_RUA, LON_MAX, LON_MIN, NOS_CSV)
from dijkstra import INF, melhor_rota

SATELITE = "Satélite + grafo"
SO_GRAFO = "Só o grafo (fundo branco)"

# cor das ruas por fundo: amarelo contrasta com o satélite, azul-escuro com o branco
COR_RUA = {SATELITE: "#ffd400", SO_GRAFO: "#1f4e79"}
COR_NO = {"esquina": "red", "centro": "cyan"}
COR_RUA_CASA = {SATELITE: "#ffffff", SO_GRAFO: "#999999"}  # arestas rua -> casa, discretas
COR_ROTA = "#1565c0"            # rota escolhida: azul, tracejada e animada no sentido da entrega
COR_ROTA_PULSO = "#90caf9"
COR_ROTA_DISTANCIA = "#e040fb"  # rota só por distância (comparação), linha fina contínua
RAIO_CLIQUE = 20  # m: o clique escolhe a casa mais próxima, se estiver a até essa distância
TILES_ESRI = "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"


@st.cache_data
def _ler(versao):
    """`versao` (datas de modificação dos CSVs) faz o cache ser refeito quando os dados são gerados de novo."""
    nos = pd.read_csv(NOS_CSV).set_index("id")
    trechos = pd.read_csv(ARESTAS_CSV)
    casas = pd.read_csv(CASAS_CSV).set_index("id_casa")
    rua_casa = pd.read_csv(ARESTAS_CASAS_CSV)
    arestas = grafo.montar()
    grafos = {com_niveis: grafo.adjacencia(arestas, com_niveis) for com_niveis in (True, False)}
    loja = grafo.coordenadas_loja(casas.reset_index())
    return nos, trechos, casas, rua_casa, arestas.set_index(["u", "v"]), grafos, loja


def versao_dados():
    """Datas de modificação dos CSVs: se os dados forem gerados de novo, os caches são refeitos."""
    return tuple(p.stat().st_mtime_ns for p in (NOS_CSV, ARESTAS_CSV, CASAS_CSV, ARESTAS_CASAS_CSV))


def carregar():
    return _ler(versao_dados())


def coordenada(v, nos, casas, loja):
    """[lat, lon] de qualquer vértice: loja, casa ("h<id_casa>") ou nó de rua."""
    if v == LOJA_ID:
        return list(loja)
    c = casas.loc[int(v[1:])] if v.startswith("h") else nos.loc[v]
    return [c.lat, c.lon]


def rotulo_vertice(v, casas):
    if v == LOJA_ID:
        return f"Loja {LOJA_NOME}"
    if v.startswith("h"):
        return rotulo_casa(int(v[1:]), casas.loc[int(v[1:])])
    return f"vértice {v}"


def rotulo_curto(v, casas):
    """Rótulo fixo no mapa: só "rua, número" (o endereço completo fica na barra lateral e na dica)."""
    if v == LOJA_ID:
        return f"Loja {LOJA_NOME}"
    if v.startswith("h"):
        c = casas.loc[int(v[1:])]
        return f"{nome_rua(c).title()}, {rotulo_numero(c.numero)}"
    return f"vértice {v}"


def rotulo_casa(id_casa, casa):
    numero = "s/n" if casa.numero == 0 else int(casa.numero)
    return f"{casa.rua}, {numero} · {casa.bairro.title()} (casa {id_casa})"


def nome_rua(casa):
    return casa.rua if casa.tipo == "RUA" else f"{casa.tipo} {casa.rua}"


def rotulo_numero(numero):
    return "s/n" if numero == 0 else str(int(numero))


def opcoes_endereco(casas):
    """id_casa -> "RUA, número · Bairro", ordenado por rua e número (s/n no fim da rua)."""
    ordem = casas.assign(_rua=casas.apply(nome_rua, axis=1), _num=casas.numero.where(casas.numero > 0, 10**9))
    ordem = ordem.sort_values(["_rua", "_num", "bairro"])
    rotulos = {i: f"{c._rua}, {rotulo_numero(c.numero)} · {c.bairro.title()}" for i, c in ordem.iterrows()}
    repetidos = pd.Series(rotulos).duplicated(keep=False)  # vários s/n na mesma rua e bairro
    return {i: f"{r} (casa {i})" if repetidos[i] else r for i, r in rotulos.items()}


def legenda_sn(v, casas):
    if v.startswith("h") and casas.loc[int(v[1:])].numero == 0:
        st.caption("**s/n** = sem número: o IBGE registrou endereços sem numeração nesse trecho da rua; "
                   "os de um mesmo lado de quarteirão ficam representados por um único ponto no mapa.")


def seletor_origem(casas):
    """A loja (padrão) ou qualquer endereço, num campo só com busca. Devolve o id do vértice."""
    rotulos = {LOJA_ID: f"Loja {LOJA_NOME} ({LOJA_RUA.title()}, {LOJA_NUMERO}) · padrão"} | {f"h{i}": r for i, r in opcoes_endereco(casas).items()}
    v = st.selectbox("Endereço de origem", list(rotulos), key="origem", format_func=rotulos.get,
                     help="Digite para filtrar: parte do nome da rua, o número ou o bairro.")
    legenda_sn(v, casas)
    return v


def seletor_destino(casas, vertices):
    """Destino por endereço ou pelo ID do vértice; devolve o id do vértice ou None."""
    forma = st.radio("Buscar por", ["Endereço", "ID do vértice"], horizontal=True, key="destino-forma")
    if forma == "Endereço":
        rotulos = {f"h{i}": r for i, r in opcoes_endereco(casas).items()}
        v = st.selectbox("Endereço de destino", list(rotulos), key="destino-casa", format_func=rotulos.get,
                         help="Digite para filtrar: parte do nome da rua, o número ou o bairro.")
        legenda_sn(v, casas)
        return v
    v = st.text_input("ID do vértice", placeholder="ex.: h45, c104, e2479554862", key="destino-id").strip()
    st.caption("Casas começam com **h** (h45 = casa 45), centros com **c** e esquinas com **e**. "
               "Passe o mouse sobre um ponto do mapa para ver o ID.")
    if not v:
        return None
    if v == LOJA_ID:
        st.warning("A loja não pode ser destino; escolha outro vértice.")
        return None
    if v not in vertices:
        st.error(f"Não existe vértice com ID {v!r}.")
        return None
    st.caption(f"Destino: {rotulo_vertice(v, casas)}")
    return v


def casa_mais_proxima(lat, lon, casas):
    """(vértice "h<id_casa>", distância em m) da casa mais perto do ponto clicado."""
    dy = (casas.lat - lat) * 110_540
    dx = (casas.lon - lon) * 111_320 * math.cos(math.radians(lat))
    dist = (dx ** 2 + dy ** 2) ** 0.5
    return f"h{dist.idxmin()}", float(dist.min())


def tratar_clique(estado, chave_mapa, casas):
    """Clique no mapa -> casa mais próxima -> janela de confirmação (nada muda sem confirmar).

    O estado do mapa continua guardado depois do clique, então cada clique é identificado pelo mapa, pelo
    contador de cliques em objetos (sobe a cada clique numa casa, mesmo repetido) e pela coordenada."""
    estado = estado or {}
    clique = estado.get("last_object_clicked") or estado.get("last_clicked")
    assinatura = (chave_mapa, estado.get("last_object_clicked_count"), str(estado.get("last_clicked")))
    if not clique or assinatura == st.session_state.get("_ultimo_clique"):
        return
    st.session_state["_ultimo_clique"] = assinatura
    v, dist = casa_mais_proxima(clique["lat"], clique["lng"], casas)
    if dist > RAIO_CLIQUE:
        st.toast("Nenhuma casa nesse ponto. Clique sobre uma casa (ponto laranja); se precisar, aproxime o mapa.")
        return
    confirmar_casa(v, casas)


@st.dialog("Confirmar endereço", width="medium")
def confirmar_casa(v, casas):
    st.write("Você está selecionando:")
    st.markdown(f"#### {rotulo_vertice(v, casas)}")
    legenda_sn(v, casas)
    st.write("É esse mesmo? Usar este endereço como:")
    origem, destino, cancelar = st.columns(3)
    if origem.button("Origem", icon=":material/trip_origin:", type="primary", width="stretch"):
        st.session_state["_aplicar"] = ("origem", v)
        st.rerun()
    if destino.button("Destino", icon=":material/flag:", type="primary", width="stretch"):
        st.session_state["_aplicar"] = ("destino", v)
        st.rerun()
    if cancelar.button("Cancelar", width="stretch"):
        st.rerun()


def aplicar_confirmacao(casas):
    """Antes de desenhar os campos: põe a casa confirmada no campo de origem ou de destino."""
    papel, v = st.session_state.pop("_aplicar", (None, None))
    if papel == "origem":
        st.session_state["origem"] = v
    elif papel == "destino":
        st.session_state["destino-forma"] = "Endereço"
        st.session_state["destino-casa"] = v
    if papel:
        st.toast(f"{papel.capitalize()} definida: {rotulo_vertice(v, casas)}")


def com_saida_da_origem(grafos, arestas, rua_casa, origem):
    """Casa como origem: como a loja (grafo.py), ela sai para os mesmos nós de rua que a ligam, com a mesma
    distância e sem nível. Só para este cálculo; o grafo do grupo não é alterado."""
    if origem == LOJA_ID:
        return grafos, arestas
    saida = rua_casa[rua_casa.v == origem]
    novas = pd.DataFrame(dict(u=origem, v=saida.u.values, tipo="saída da casa", comprimento=saida.comprimento.values,
                              inclinacao=float("nan"), nivel=None, multiplicador=1.0,
                              peso=saida.comprimento.values)).set_index(["u", "v"])
    grafos = {k: {**g, origem: list(zip(saida.u, saida.comprimento))} for k, g in grafos.items()}
    return grafos, pd.concat([arestas, novas])


def resumo_rota(rota, arestas):
    """Uma linha por aresta da rota, com distância, inclinação, nível e peso."""
    linhas = []
    for u, v in zip(rota, rota[1:]):
        a = arestas.loc[(u, v)]
        linhas.append(dict(de=u, para=v, tipo=a.tipo, comprimento_m=round(a.comprimento, 1),
                           inclinacao_pct=None if pd.isna(a.inclinacao) else round(a.inclinacao, 2),
                           nivel=a.nivel if isinstance(a.nivel, str) else "sem nível",
                           multiplicador=a.multiplicador, peso=round(a.peso, 1)))
    return pd.DataFrame(linhas)


def desenhar_rota(m, modo, rota, arestas, coord, por_nivel=True):
    """Rota escolhida: linha azul tracejada e animada no sentido origem -> destino, com setas.
    Rota só por distância (comparação): linha rosa fina contínua. Passe o mouse num trecho para ver os detalhes."""
    grupo = folium.FeatureGroup("Rota" if por_nivel else "Rota só por distância").add_to(m)
    pontos = [coord(v) for v in rota]
    if por_nivel:
        folium.PolyLine(pontos, color="white" if modo == SATELITE else "#0d1b2a", weight=11, opacity=0.6
                        ).add_to(grupo)  # contorno, para a rota se destacar do fundo
        plugins.AntPath(pontos, color=COR_ROTA, pulse_color=COR_ROTA_PULSO, weight=7, opacity=1,
                        dash_array=[14, 18], delay=900).add_to(grupo)
        linha = folium.PolyLine(pontos, opacity=0, weight=1).add_to(grupo)
        plugins.PolyLineTextPath(linha, "      ➤      ", repeat=True, offset=5,
                                 attributes={"fill": COR_ROTA, "font-size": "16", "font-weight": "bold"}).add_to(grupo)
    else:
        folium.PolyLine(pontos, color=COR_ROTA_DISTANCIA, weight=3, opacity=0.9).add_to(grupo)
    for u, v in zip(rota, rota[1:]):  # trechos invisíveis, só para a dica ao passar o mouse
        a = arestas.loc[(u, v)]
        inc = "" if pd.isna(a.inclinacao) else f", inclinação {a.inclinacao:+.1f}%"
        nivel = a.nivel if isinstance(a.nivel, str) else "sem nível"
        titulo = "" if por_nivel else "Rota só por distância: "
        folium.PolyLine([coord(u), coord(v)], color=COR_ROTA, weight=14, opacity=0,
                        tooltip=f"{titulo}{u} → {v}: {a.comprimento:.1f} m{inc} ({nivel}), peso {a.peso:.1f}"
                        ).add_to(grupo)


def marcador(m, ponto, papel, texto, cor, icone):
    """Marcador com ícone e rótulo sempre visível ("Origem" / "Destino")."""
    folium.Marker(ponto, icon=folium.Icon(color=cor, icon=icone, prefix="fa"),
                  tooltip=folium.Tooltip(f"<b>{papel}</b><br>{texto}", permanent=True, direction="top",
                                         offset=(0, -30))).add_to(m)


def construir_mapa(modo, nos, trechos, casas, rua_casa, mostrar, loja, origem, destino, rota, rota_distancia, arestas,
                   etapa=lambda msg: None):
    """`etapa(msg)` é chamado a cada fase, para a interface mostrar o andamento."""
    etapa("Preparando o fundo do mapa…")
    m = folium.Map(location=[(LAT_MIN + LAT_MAX) / 2, (LON_MIN + LON_MAX) / 2], zoom_start=17,
                   tiles=None, max_zoom=19)
    if modo == SATELITE:
        folium.TileLayer(TILES_ESRI, attr="Esri World Imagery", name="Satélite", max_zoom=19).add_to(m)
    else:  # sem tiles: o fundo do Leaflet passa a ser branco
        m.get_root().header.add_child(
            folium.Element("<style>.leaflet-container{background:#ffffff !important;}</style>"))

    if mostrar["trechos"]:
        etapa(f"Traçando {len(trechos)} trechos de rua…")
        grupo = folium.FeatureGroup("Trechos").add_to(m)
        for t in trechos.itertuples():
            a, b = nos.loc[t.u], nos.loc[t.v]
            folium.PolyLine([[a.lat, a.lon], [b.lat, b.lon]], color=COR_RUA[modo], weight=3,
                            tooltip=f"{t.u} — {t.v}: {t.comprimento:.1f} m").add_to(grupo)
    if mostrar["rua_casa"]:
        etapa(f"Traçando {len(rua_casa)} arestas rua → casa…")
        grupo = folium.FeatureGroup("Arestas rua → casa").add_to(m)
        for a in rua_casa.itertuples():
            n, c = nos.loc[a.u], casas.loc[int(a.v[1:])]
            folium.PolyLine([[n.lat, n.lon], [c.lat, c.lon]], color=COR_RUA_CASA[modo], weight=1, opacity=0.7,
                            tooltip=f"{a.u} → {a.v} ({rotulo_casa(int(a.v[1:]), c)}): {a.comprimento:.1f} m"
                            ).add_to(grupo)
    for tipo, cor in COR_NO.items():
        if not mostrar[tipo]:
            continue
        etapa(f"Definindo os nós do tipo {tipo}…")
        grupo = folium.FeatureGroup(f"{tipo.capitalize()}s").add_to(m)
        for i, n in nos[nos.tipo == tipo].iterrows():
            alt = "" if pd.isna(n.altitude) else f" | {n.altitude:.0f} m"
            folium.CircleMarker([n.lat, n.lon], radius=4 if tipo == "esquina" else 3, color=cor,
                                fill=True, fill_opacity=1, tooltip=f"{i}{alt}").add_to(grupo)
    if mostrar["casas"]:
        etapa(f"Posicionando {len(casas)} casas…")
        grupo = folium.FeatureGroup("Casas").add_to(m)
        for i, c in casas.iterrows():
            folium.CircleMarker([c.lat, c.lon], radius=3, color="#ff8c00", fill=True, fill_opacity=1,
                                tooltip=rotulo_casa(i, c)).add_to(grupo)

    if mostrar["ajuste"]:
        etapa("Desenhando o ajuste das casas…")
        grupo = folium.FeatureGroup("Ajuste das casas").add_to(m)
        for i, c in casas.iterrows():
            folium.PolyLine([[c.lat_ibge, c.lon_ibge], [c.lat, c.lon]], color="white", weight=1,
                            tooltip=f"casa {i}: {c.deslocamento:.0f} m do ponto do IBGE").add_to(grupo)
            folium.CircleMarker([c.lat_ibge, c.lon_ibge], radius=2, color="#a000c8", fill=True,
                                fill_opacity=1, tooltip=f"Ponto do IBGE da casa {i}").add_to(grupo)

    def coord(v):
        return coordenada(v, nos, casas, loja)

    if rota_distancia:
        desenhar_rota(m, modo, rota_distancia, arestas, coord, por_nivel=False)
    if rota:
        etapa("Tracejando a rota…")
        desenhar_rota(m, modo, rota, arestas, coord)

    etapa("Marcando a origem e o destino…")
    if origem != LOJA_ID:  # a loja continua visível, discreta, quando não é a origem
        folium.Marker(list(loja), tooltip=f"Loja {LOJA_NOME}",
                      icon=folium.Icon(color="gray", icon="shopping-cart", prefix="fa")).add_to(m)
    marcador(m, coord(origem), "Origem", rotulo_curto(origem, casas), "green",
             "shopping-cart" if origem == LOJA_ID else "bicycle")
    if destino:
        marcador(m, coord(destino), "Destino", rotulo_curto(destino, casas), "red", "flag-checkered")

    etapa("Ajustando o enquadramento…")
    if rota:
        pontos = [coord(v) for v in rota + (rota_distancia or [])]
        lats, lons = [p[0] for p in pontos], [p[1] for p in pontos]
        m.fit_bounds([[min(lats), min(lons)], [max(lats), max(lons)]], padding=(80, 80))  # margem para os rótulos de origem e destino
    else:
        m.fit_bounds([[LAT_MIN, LON_MIN], [LAT_MAX, LON_MAX]])
    return m


# ---- Mapa sem recarregar a cada clique -------------------------------------------------------------------
# O st_folium leva ~5 s para converter este mapa (1.703 casas) em JavaScript, e faz isso em toda execução,
# inclusive quando só se clicou numa casa. Aqui a conversão é feita uma vez por "conteúdo" de mapa
# (fundo, camadas, origem, destino, rotas) e guardada; o clique reaproveita o resultado e o navegador,
# recebendo exatamente os mesmos dados, não redesenha o mapa.
MAPAS_EM_CACHE = 12
_trava_conversao = threading.Lock()


@st.cache_resource
def _mapas_convertidos():
    return OrderedDict()


def converter_mapa(mapa, altura, objetos_retornados):
    """Roda o próprio st_folium, mas captura os argumentos que ele mandaria ao navegador em vez de enviá-los."""
    capturado = {}
    with _trava_conversao:
        original = streamlit_folium._component_func
        streamlit_folium._component_func = lambda **argumentos: capturado.update(argumentos)
        try:
            st_folium(mapa, height=altura, use_container_width=True, returned_objects=objetos_retornados)
        finally:
            streamlit_folium._component_func = original
    for argumento in ("key", "on_change"):  # dependem da chave de quem desenha; refeitos em desenhar_mapa
        capturado.pop(argumento, None)
    return capturado


def desenhar_mapa(conteudo, montar, chave, altura=650, objetos_retornados=("last_clicked", "last_object_clicked",
                                                                       "last_object_clicked_count")):
    """Igual a st_folium(montar(), key=chave), mas sem montar e converter de novo um mapa já convertido."""
    convertidos = _mapas_convertidos()
    conteudo = (conteudo, altura, tuple(objetos_retornados))  # o que vai para o navegador também depende disso
    if conteudo in convertidos:
        convertidos.move_to_end(conteudo)
    else:
        with st.spinner("Montando o mapa…"):
            convertidos[conteudo] = converter_mapa(montar(), altura, list(objetos_retornados))
        while len(convertidos) > MAPAS_EM_CACHE:
            convertidos.popitem(last=False)
    argumentos = dict(convertidos[conteudo])
    chave_componente = streamlit_folium.generate_js_hash(argumentos["script"], chave, False)

    def ao_mudar():  # o mesmo que o st_folium faz: o retorno fica em st.session_state[chave]
        st.session_state[chave] = st.session_state.get(chave_componente, {})

    return streamlit_folium._component_func(**argumentos, key=chave_componente, on_change=ao_mudar)


@st.fragment
def area_do_mapa(modo, nos, trechos, casas, rua_casa, mostrar, loja, origem, destino, rota, rota_dist, arestas,
                 comparar):
    """Só este trecho é reexecutado quando se clica no mapa: a barra lateral e o painel não piscam.
    O clique abre a confirmação; o mapa só muda depois de confirmar."""
    chave_mapa = f"mapa-{modo}-{sorted(mostrar.items())}-{origem}-{destino}-{comparar}"
    tratar_clique(st.session_state.get(chave_mapa), chave_mapa, casas)
    conteudo = (versao_dados(), modo, tuple(sorted(mostrar.items())), origem, destino, tuple(rota),
                tuple(rota_dist or ()))
    desenhar_mapa(conteudo, lambda: construir_mapa(modo, nos, trechos, casas, rua_casa, mostrar, loja, origem,
                                                    destino, rota, rota_dist, arestas), chave_mapa)


def painel_rota(rota, custo, rota_dist, arestas):
    """Números da rota (e da comparação) na coluna ao lado do mapa."""
    tabela = resumo_rota(rota, arestas)
    distancia = tabela.comprimento_m.sum()
    st.metric("Distância", f"{distancia:.0f} m")
    st.metric("Custo (com níveis)", f"{custo:.1f}")
    por_nivel = tabela.groupby("nivel").comprimento_m.sum()
    st.caption("Metros por nível: " + " · ".join(
        f"{n} {por_nivel.get(n, 0):.0f}" for n in ("fácil", "moderado", "difícil", "sem nível")))
    if rota_dist is not None:
        t_dist = resumo_rota(rota_dist, arestas)
        st.markdown("**Rota só por distância** (tracejada)")
        if rota_dist == rota:
            st.success("É a mesma rota: os níveis não mudaram o caminho.")
        else:
            st.metric("Distância", f"{t_dist.comprimento_m.sum():.0f} m",
                      delta=f"{t_dist.comprimento_m.sum() - distancia:+.0f} m", delta_color="off")
            st.metric("Custo dela com níveis", f"{t_dist.peso.sum():.1f}",
                      delta=f"{t_dist.peso.sum() - custo:+.1f}", delta_color="inverse")
            st.caption("A rota com níveis é mais longa, mas evita subidas: o custo dela é menor.")


def ajuda():
    st.markdown("""
### Como usar a interface

**1. Escolha a origem e o destino** (barra lateral). A origem padrão é a loja (Luminarie Residence),
mas pode ser qualquer endereço.
- *Endereço*: um campo só, no formato "RUA, número · Bairro". Clique nele e digite parte do nome da rua,
  o número ou o bairro para filtrar. A lista tem só os endereços que existem na base do IBGE (CNEFE 2022).
- *ID do vértice* (só destino): digite o ID de qualquer vértice (h45 = casa 45, c104 = centro, e… = esquina).
- *Clique no mapa*: clique sobre uma casa (ponto laranja). Abre uma janela mostrando o endereço da casa
  clicada; confirme se ela será a **origem** ou o **destino**, ou cancele. Nada muda sem confirmar.
  Se o clique cair longe de qualquer casa (mais de 20 m), aparece um aviso: aproxime o mapa e tente de novo.

A melhor rota é calculada na hora pelo **Dijkstra do grupo** e desenhada no mapa como uma **linha azul
tracejada**, que se move e tem setas (➤) no sentido da origem para o destino. A origem tem um marcador verde
(carrinho para a loja, bicicleta para uma casa) e o destino um marcador vermelho com bandeira, ambos com
rótulo. Passe o mouse sobre um trecho da rota para ver distância, inclinação, nível e peso.
Ao lado do mapa aparecem a distância, o custo e os metros em cada nível; abaixo, "Passo a passo da rota".

Quando a origem é uma casa, ela sai para os mesmos nós de rua que a ligam ao grafo, como a loja.

**Comparar com a rota só por distância** (barra lateral) desenha, numa linha rosa fina, a rota que ignora
os níveis (multiplicador 1,0 em tudo), para ver quando a dificuldade muda o caminho.

**2. Escolha o fundo do mapa.**
- *Satélite + grafo*: imagem de satélite com o grafo desenhado por cima (ruas em amarelo).
- *Só o grafo (fundo branco)*: apenas o grafo, sem imagem (ruas em azul), bom para ver a estrutura.

**3. Ligue ou desligue camadas**: trechos, arestas rua → casa, esquinas, centros, casas e o ajuste das casas
(traço branco do ponto original do IBGE, em roxo, até o ponto usado no grafo).

**4. Explore o mapa.** Arraste para mover, use a roda do mouse ou os botões +/− para dar zoom e
passe o mouse sobre um ponto para ver detalhes (ID e altitude do vértice, comprimento do trecho,
endereço da casa, nível e peso de cada trecho da rota). O marcador verde é a loja e o vermelho é o destino.

**5. Acompanhe o carregamento.** Quando o mapa precisa ser refeito (nova origem ou destino, outro fundo ou
outras camadas), aparece "Montando o mapa…" com um círculo girando; da primeira vez leva alguns segundos.
Clicar numa casa não recarrega o mapa: só abre a confirmação. Voltar a uma combinação já vista é instantâneo.

### Legenda do grafo
| Elemento | O que é |
|---|---|
| Ponto vermelho | **Esquina**: cruzamento ou ponta de rua (OpenStreetMap) |
| Ponto ciano | **Centro**: ponto no meio do quarteirão, um a cada 50 m |
| Ponto laranja | **Casa**: endereço do IBGE, colocado no lote em frente à sua rua |
| Ponto roxo | Coordenada original do IBGE (camada "Ajuste das casas") |
| Linha | **Trecho** de rua entre dois vértices |
| Linha fina | **Aresta rua → casa**: liga o nó de rua à casa (só nesse sentido) |
| Azul tracejado com setas ➤ | **Rota** escolhida, no sentido origem → destino |
| Marcador verde | **Origem** (carrinho = loja, bicicleta = casa) |
| Marcador vermelho com bandeira | **Destino** |
| Marcador cinza | Loja, quando ela não é a origem |
| Rosa fino | Rota só por distância (comparação) |

### Níveis de dificuldade (na dica de cada trecho e no painel ao lado do mapa)
| Nível | Critério | Peso |
|---|---|---|
| Fácil | Descida ou plano, inclinação abaixo de 2% | 0,9 × distância |
| Moderado | Subida de 2% a 5% | 1,0 × distância |
| Difícil | Subida acima de 5% | 1,1 × distância |
| Sem nível | Saída da origem ou chegada na casa | distância |

### Como o peso é calculado
Cada aresta tem peso **w(u, v) = d · m(nível(u, v))**, em que d é a distância em metros e m o multiplicador
do nível. A inclinação é medida no sentido da aresta, de esquina a esquina do quarteirão:
**i = (h_v − h_u) / d × 100**. Por isso a mesma rua pode ser difícil na subida e fácil na descida.

### Como a casa se liga à rua
Ao longo de um quarteirão os nós de rua ficam em ordem: esquina, centros, esquina. Cada nó de rua se liga
às casas que ficam entre o nó anterior e o próximo, incluindo as que estão na frente deles. Por isso cada
casa recebe 2 ou 3 arestas. O comprimento é a distância em linha reta do nó até a casa. O vértice da casa
tem o id "h" seguido do número da casa (por exemplo, h45 é a casa 45).

### O que é "s/n"?
**s/n significa "sem número".** Algumas casas, condomínios ou lotes constam no IBGE sem numeração.
Como não dá para distingui-los, os registros sem número de um mesmo lado de quarteirão viram **uma única casa**
no grafo. Por isso uma rua pode ter mais de um "s/n" na lista, cada um com o bairro e o número da casa.

### Por que a casa não fica exatamente no ponto do IBGE?
O IBGE registra a coordenada com o GPS do recenseador, parado na calçada: o ponto cai perto do meio da rua,
às vezes do lado errado, fora de ordem ou com várias casas no mesmo lugar. Por isso cada casa é associada ao
seu quarteirão, posta em ordem de número ao longo da calçada e colocada no lote, do lado certo da rua
(detalhes em `src/cnefe.py`).

""")


def main():
    st.set_page_config(page_title="Delivery de Bicicletas — Limeira", layout="wide")
    st.title("Delivery de Bicicletas — Jardim Senador Vergueiro e arredores")
    nos, trechos, casas, rua_casa, arestas, grafos, loja = carregar()

    with st.sidebar:
        aplicar_confirmacao(casas)
        st.info("Dica: **clique numa casa do mapa** para escolhê-la como origem ou destino.", icon=":material/touch_app:")
        st.header("Origem")
        origem = seletor_origem(casas)
        st.header("Destino")
        destino = seletor_destino(casas, grafos[True])

        st.header("Visualização")
        comparar = st.checkbox("Comparar com a rota só por distância", False)
        modo = st.radio("Fundo do mapa", [SATELITE, SO_GRAFO])
        st.caption("Camadas")
        mostrar = {
            "trechos": st.checkbox("Trechos (ruas)", True),
            "rua_casa": st.checkbox("Arestas rua → casa", False),
            "esquina": st.checkbox("Esquinas", True),
            "centro": st.checkbox("Centros", True),
            "casas": st.checkbox("Casas", True),
            "ajuste": st.checkbox("Ajuste das casas (IBGE → lote)", False),
        }

    grafos, arestas = com_saida_da_origem(grafos, arestas, rua_casa, origem)
    rota, custo, rota_dist = [], INF, None
    if destino and destino != origem:
        custo, rota = melhor_rota(grafos[True], origem, destino)
        if comparar and rota:
            rota_dist = melhor_rota(grafos[False], origem, destino)[1]

    aba_mapa, aba_ajuda = st.tabs(["Mapa", "Ajuda"])
    with aba_ajuda:
        ajuda()
    with aba_mapa:
        col_mapa, col_info = st.columns([4, 1])
        with col_info:
            if not destino:
                st.info("Escolha um destino na barra lateral ou clicando numa casa do mapa.")
            elif destino == origem:
                st.warning("Origem e destino são o mesmo endereço.")
            elif not rota:
                st.error("Não há rota da origem até esse destino.")
            else:
                painel_rota(rota, custo, rota_dist, arestas)
            with st.expander("Números do grafo"):
                st.write(f"{len(nos)} vértices de rua, {len(casas)} casas e a loja; "
                         f"{len(trechos)} trechos de rua (2 arestas cada), {len(rua_casa)} arestas rua → casa.")

        with col_mapa:
            area_do_mapa(modo, nos, trechos, casas, rua_casa, mostrar, loja, origem, destino, rota, rota_dist,
                         arestas, comparar)
            if rota:
                with st.expander("Passo a passo da rota"):
                    st.caption(f"{len(rota)} vértices: {' → '.join(rota)}")
                    st.dataframe(resumo_rota(rota, arestas), hide_index=True, width="stretch")


if __name__ == "__main__":
    main()
