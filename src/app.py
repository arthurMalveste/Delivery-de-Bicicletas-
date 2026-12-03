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
from branca.element import MacroElement
from folium import plugins
from jinja2 import Template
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
COR_CASA = "#ff8c00"
COR_IBGE = "#a000c8"  # ponto original do IBGE (camada "Ajuste das casas")
COR_ROTA = "#1565c0"            # rota escolhida: azul, tracejada e animada no sentido da entrega
COR_ROTA_PULSO = "#90caf9"
COR_ROTA_DISTANCIA = "#e040fb"  # rota só por distância (comparação), linha fina contínua
# "Colorir a rota por nível": cada trecho com a cor do seu nível, no sentido loja -> destino
COR_NIVEL = {"fácil": "#2e9e3f", "moderado": "#fdd835", "difícil": "#e53935"}
COR_SEM_NIVEL = "#9e9e9e"  # arestas loja -> rua e rua -> casa (multiplicador fixo 1,0)
RAIO_CLIQUE = 20  # m: só casas a até essa distância do clique entram na confirmação
CASAS_NA_CONFIRMACAO = 3  # a mais próxima e até 2 vizinhas, para corrigir um clique impreciso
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


def casas_proximas(lat, lon, casas, quantas=CASAS_NA_CONFIRMACAO):
    """[(vértice "h<id_casa>", distância em m), ...] das casas mais perto do clique, até RAIO_CLIQUE."""
    dy = (casas.lat - lat) * 110_540
    dx = (casas.lon - lon) * 111_320 * math.cos(math.radians(lat))
    dist = ((dx ** 2 + dy ** 2) ** 0.5).nsmallest(quantas)
    return [(f"h{i}", float(d)) for i, d in dist.items() if d <= RAIO_CLIQUE]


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
    candidatas = casas_proximas(clique["lat"], clique["lng"], casas)
    if not candidatas:
        st.toast("Nenhuma casa nesse ponto. Clique sobre uma casa (ponto laranja); se precisar, aproxime o mapa.")
        return
    confirmar_casa(candidatas, casas)


@st.dialog("Confirmar endereço", width="medium")
def confirmar_casa(candidatas, casas):
    """Mostra a casa mais próxima do clique e, se houver, as vizinhas: com o mapa afastado as casas ficam
    muito juntas e o clique pode pegar a do lado."""
    if len(candidatas) == 1:
        v = candidatas[0][0]
        st.write("Você está selecionando:")
        st.markdown(f"#### {rotulo_vertice(v, casas)}")
    else:
        st.write("Casas mais próximas do clique (a primeira é a mais perto). Escolha a certa:")
        distancias = dict(candidatas)
        v = st.radio("Casa", list(distancias), label_visibility="collapsed",
                     format_func=lambda h: f"{rotulo_vertice(h, casas)} — a {distancias[h]:.0f} m do clique")
    legenda_sn(v, casas)
    st.write(f"É esse mesmo? A rota sai da loja **{LOJA_NOME}** até este endereço.")
    destino, cancelar = st.columns(2)
    if destino.button("Usar como destino", icon=":material/flag:", type="primary", width="stretch"):
        st.session_state["_aplicar"] = v
        st.rerun()
    if cancelar.button("Cancelar", width="stretch"):
        st.rerun()


def aplicar_confirmacao(casas):
    """Antes de desenhar os campos: põe a casa confirmada no campo de destino."""
    v = st.session_state.pop("_aplicar", None)
    if v:
        st.session_state["destino-forma"] = "Endereço"
        st.session_state["destino-casa"] = v
        st.toast(f"Destino definido: {rotulo_vertice(v, casas)}")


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


def desenhar_rota(m, modo, rota, arestas, coord, por_nivel=True, colorir=False):
    """Rota escolhida: linha azul tracejada e animada no sentido origem -> destino, com setas.
    Com `colorir`, cada trecho leva a cor do seu nível (o nível já vem do grafo, não é recalculado aqui).
    Rota só por distância (comparação): linha rosa fina contínua. Passe o mouse num trecho para ver os detalhes."""
    grupo = folium.FeatureGroup("Rota" if por_nivel else "Rota só por distância").add_to(m)
    pontos = [coord(v) for v in rota]
    if por_nivel:
        folium.PolyLine(pontos, color="white" if modo == SATELITE else "#0d1b2a", weight=11, opacity=0.6
                        ).add_to(grupo)  # contorno, para a rota se destacar do fundo
        if colorir:
            for u, v in zip(rota, rota[1:]):
                folium.PolyLine([coord(u), coord(v)], color=cor_nivel(arestas.loc[(u, v)].nivel), weight=7,
                                opacity=1).add_to(grupo)
        else:
            plugins.AntPath(pontos, color=COR_ROTA, pulse_color=COR_ROTA_PULSO, weight=7, opacity=1,
                            dash_array=[14, 18], delay=900).add_to(grupo)
        linha = folium.PolyLine(pontos, opacity=0, weight=1).add_to(grupo)
        cor_seta = "#1b1b1b" if colorir else COR_ROTA
        plugins.PolyLineTextPath(linha, "      ➤      ", repeat=True, offset=5,
                                 attributes={"fill": cor_seta, "font-size": "16", "font-weight": "bold"}).add_to(grupo)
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


def cor_nivel(nivel):
    return COR_NIVEL.get(nivel, COR_SEM_NIVEL) if isinstance(nivel, str) else COR_SEM_NIVEL


def marcador(m, ponto, papel, texto, cor, icone, lado="top"):
    """Marcador com ícone e rótulo sempre visível ("Origem" / "Destino"), acima ("top") ou abaixo ("bottom")."""
    folium.Marker(ponto, icon=folium.Icon(color=cor, icon=icone, prefix="fa"),
                  tooltip=folium.Tooltip(f"<b>{papel}</b><br>{texto}", permanent=True, direction=lado,
                                         offset=(0, -30) if lado == "top" else (0, 2), class_name="rotulo-fixo")
                  ).add_to(m)


class BotaoVerPercurso(MacroElement):
    """Botão "Ver percurso" no canto do mapa: esconde os rótulos de origem e destino, deixa os marcadores
    transparentes e recolhe a legenda, para ver rotas curtas (pontos perto um do outro). Clicar de novo desfaz.
    É só visual, no navegador: não recalcula nada e não conta como clique no mapa."""
    _template = Template("""
{% macro header(this, kwargs) %}
<style>
.so-percurso .rotulo-fixo { display: none !important; }
.so-percurso .awesome-marker, .so-percurso .awesome-marker-shadow { opacity: .3; }
</style>
{% endmacro %}
{% macro script(this, kwargs) %}
(function () {
  function montar() {
    var mapa = document.querySelector(".leaflet-container");
    var canto = mapa && mapa.querySelector(".leaflet-top.leaflet-right");
    if (!canto) { return setTimeout(montar, 100); }
    if (canto.querySelector(".ver-percurso")) { return; }
    var caixa = L.DomUtil.create("div", "leaflet-bar leaflet-control ver-percurso", canto);
    var botao = L.DomUtil.create("a", "", caixa);
    botao.href = "#";
    botao.style.cssText = "width:auto;padding:0 10px;font:600 13px sans-serif;white-space:nowrap";
    botao.title = "Esconde os rótulos, deixa os marcadores transparentes e recolhe a legenda";
    botao.textContent = "Ver percurso";
    L.DomEvent.disableClickPropagation(caixa);
    L.DomEvent.on(botao, "click", function (e) {
      L.DomEvent.preventDefault(e);
      var ligado = mapa.classList.toggle("so-percurso");
      botao.textContent = ligado ? "Mostrar rótulos" : "Ver percurso";
      var legenda = document.querySelector("details.legenda-mapa");
      if (legenda) { legenda.open = !ligado; }
    });
  }
  montar();
})();
{% endmacro %}
""")


def lado_do_rotulo(ponto, rota_pontos):
    """Põe o rótulo do lado oposto ao da rota: se a rota fica ao sul do marcador, o rótulo vai em cima, e
    vice-versa. Assim, com origem e destino perto um do outro, os rótulos não cobrem o percurso."""
    if not rota_pontos:
        return "top"
    centro = sum(p[0] for p in rota_pontos) / len(rota_pontos)
    return "bottom" if ponto[0] < centro else "top"


def camada_pontos(m, nome, lats, lons, dicas, cor, raio):
    """Pontos (casas, nós) como um único GeoJSON de círculos, com a dica de cada um ao passar o mouse."""
    feicoes = [{"type": "Feature", "geometry": {"type": "Point", "coordinates": [float(lon), float(lat)]},
                "properties": {"dica": dica}} for lat, lon, dica in zip(lats, lons, dicas)]
    folium.GeoJson({"type": "FeatureCollection", "features": feicoes}, name=nome,
                   marker=folium.CircleMarker(radius=raio, color=cor, fill=True, fill_color=cor, fill_opacity=1,
                                              weight=1),
                   tooltip=folium.GeoJsonTooltip(fields=["dica"], labels=False)).add_to(m)


def camada_linhas(m, nome, segmentos, dicas, estilo):
    """Segmentos (lon_a, lat_a, lon_b, lat_b) como um único GeoJSON de linhas, com dica ao passar o mouse."""
    feicoes = [{"type": "Feature", "properties": {"dica": dica},
                "geometry": {"type": "LineString", "coordinates": [[float(x1), float(y1)], [float(x2), float(y2)]]}}
               for (x1, y1, x2, y2), dica in zip(segmentos, dicas)]
    folium.GeoJson({"type": "FeatureCollection", "features": feicoes}, name=nome,
                   style_function=lambda _: estilo,
                   tooltip=folium.GeoJsonTooltip(fields=["dica"], labels=False)).add_to(m)


def legenda(m, modo, mostrar, rota, rota_distancia, niveis_rota=None):
    """`niveis_rota`: cores dos níveis presentes na rota, quando ela está colorida por nível (senão None)."""
    """Quadro no canto do mapa com o que está desenhado agora (só as camadas ligadas). Pode ser recolhido."""
    def ponto(cor):
        return f'<span style="display:inline-block;width:10px;height:10px;border-radius:50%;background:{cor}"></span>'

    def linha(cor, tracejada=False, espessura=3):
        estilo = "dashed" if tracejada else "solid"
        return f'<span style="display:inline-block;width:22px;border-top:{espessura}px {estilo} {cor}"></span>'

    def marcador_legenda(cor):
        return f'<span style="display:inline-block;width:10px;height:14px;border-radius:50% 50% 50% 0;'                f'transform:rotate(-45deg);background:{cor}"></span>'

    itens = [(marcador_legenda("#72b026"), "Loja (origem)")]
    if rota:
        itens.append((marcador_legenda("#d63e2a"), "Destino"))
        if niveis_rota is not None:  # só os níveis que aparecem nesta rota
            itens += [(linha(COR_NIVEL[n], espessura=5), f"Rota: trecho {n}") for n in COR_NIVEL
                      if COR_NIVEL[n] in niveis_rota]
            if COR_SEM_NIVEL in niveis_rota:
                itens.append((linha(COR_SEM_NIVEL, espessura=5), "Rota: saída da loja / chegada na casa"))
        else:
            itens.append((linha(COR_ROTA, tracejada=True, espessura=4), "Rota (loja → destino)"))
    if rota_distancia:
        itens.append((linha(COR_ROTA_DISTANCIA), "Rota só por distância"))
    if mostrar["trechos"]:
        itens.append((linha(COR_RUA[modo]), "Trecho de rua"))
    if mostrar["rua_casa"]:
        itens.append((linha(COR_RUA_CASA[modo] if modo == SO_GRAFO else "#9e9e9e", espessura=1), "Aresta rua → casa"))
    if mostrar["esquina"]:
        itens.append((ponto(COR_NO["esquina"]), "Esquina"))
    if mostrar["centro"]:
        itens.append((ponto(COR_NO["centro"]), "Centro de quarteirão"))
    if mostrar["casas"]:
        itens.append((ponto(COR_CASA), "Casa (clique para escolher)"))
    if mostrar["ajuste"]:
        itens.append((ponto(COR_IBGE), "Ponto original do IBGE"))
    linhas = "".join(f'<div style="display:flex;align-items:center;gap:8px;margin:3px 0">'
                     f'<span style="width:22px;display:inline-flex;justify-content:center">{simbolo}</span>{texto}</div>'
                     for simbolo, texto in itens)
    html = (f'<details open class="legenda-mapa" style="position:fixed;bottom:24px;left:10px;z-index:9999;background:rgba(255,255,255,.93);'
            f'color:#1b1b1b;padding:6px 10px;border-radius:8px;box-shadow:0 1px 5px rgba(0,0,0,.35);'
            f'font:12px/1.3 sans-serif;max-width:220px">'
            f'<summary style="cursor:pointer;font-weight:600">Legenda</summary>{linhas}</details>')
    m.get_root().html.add_child(folium.Element(html))


def construir_mapa(modo, nos, trechos, casas, rua_casa, mostrar, loja, origem, destino, rota, rota_distancia, arestas,
                   colorir=False, etapa=lambda msg: None):
    """`etapa(msg)` é chamado a cada fase, para a interface mostrar o andamento."""
    etapa("Preparando o fundo do mapa…")
    m = folium.Map(location=[(LAT_MIN + LAT_MAX) / 2, (LON_MIN + LON_MAX) / 2], zoom_start=17,
                   tiles=None, max_zoom=19)
    if modo == SATELITE:
        folium.TileLayer(TILES_ESRI, attr="Esri World Imagery", name="Satélite", max_zoom=19).add_to(m)
    else:  # sem tiles: o fundo do Leaflet passa a ser branco
        m.get_root().header.add_child(
            folium.Element("<style>.leaflet-container{background:#ffffff !important;}</style>"))

    # Cada camada vai como UM GeoJSON (e não milhares de elementos soltos): o mapa fica pronto bem mais rápido.
    if mostrar["trechos"]:
        etapa(f"Traçando {len(trechos)} trechos de rua…")
        a, b = nos.loc[trechos.u], nos.loc[trechos.v]
        camada_linhas(m, "Trechos", zip(a.lon, a.lat, b.lon, b.lat),
                      [f"{t.u} — {t.v}: {t.comprimento:.1f} m" for t in trechos.itertuples()],
                      dict(color=COR_RUA[modo], weight=3))
    if mostrar["rua_casa"]:
        etapa(f"Traçando {len(rua_casa)} arestas rua → casa…")
        n, c = nos.loc[rua_casa.u], casas.loc[rua_casa.v.str[1:].astype(int)]
        camada_linhas(m, "Arestas rua → casa", zip(n.lon, n.lat, c.lon, c.lat),
                      [f"{a.u} → {a.v} ({rotulo_casa(int(a.v[1:]), casas.loc[int(a.v[1:])])}): {a.comprimento:.1f} m"
                       for a in rua_casa.itertuples()],
                      dict(color=COR_RUA_CASA[modo], weight=1, opacity=0.7))
    for tipo, cor in COR_NO.items():
        if not mostrar[tipo]:
            continue
        etapa(f"Definindo os nós do tipo {tipo}…")
        sel = nos[nos.tipo == tipo]
        camada_pontos(m, f"{tipo.capitalize()}s", sel.lat, sel.lon,
                      [f"{i}" + ("" if pd.isna(n.altitude) else f" | {n.altitude:.0f} m") for i, n in sel.iterrows()],
                      cor, 4 if tipo == "esquina" else 3)
    if mostrar["casas"]:
        etapa(f"Posicionando {len(casas)} casas…")
        camada_pontos(m, "Casas", casas.lat, casas.lon, [rotulo_casa(i, c) for i, c in casas.iterrows()],
                      COR_CASA, 3)

    if mostrar["ajuste"]:
        etapa("Desenhando o ajuste das casas…")
        camada_linhas(m, "Ajuste das casas", zip(casas.lon_ibge, casas.lat_ibge, casas.lon, casas.lat),
                      [f"casa {i}: {c.deslocamento:.0f} m do ponto do IBGE" for i, c in casas.iterrows()],
                      dict(color="white", weight=1))
        camada_pontos(m, "Pontos do IBGE", casas.lat_ibge, casas.lon_ibge,
                      [f"Ponto do IBGE da casa {i}" for i in casas.index], COR_IBGE, 2)

    def coord(v):
        return coordenada(v, nos, casas, loja)

    if rota_distancia:
        desenhar_rota(m, modo, rota_distancia, arestas, coord, por_nivel=False)
    if rota:
        etapa("Tracejando a rota…")
        desenhar_rota(m, modo, rota, arestas, coord, colorir=colorir)

    etapa("Marcando a origem e o destino…")
    pontos_rota = [coord(v) for v in rota]
    marcador(m, coord(origem), "Origem", rotulo_curto(origem, casas), "green", "shopping-cart",
             lado_do_rotulo(coord(origem), pontos_rota))
    if destino:
        marcador(m, coord(destino), "Destino", rotulo_curto(destino, casas), "red", "flag-checkered",
                 lado_do_rotulo(coord(destino), pontos_rota))

    niveis_rota = {cor_nivel(arestas.loc[(u, v)].nivel) for u, v in zip(rota, rota[1:])} if colorir else None
    legenda(m, modo, mostrar, rota, rota_distancia, niveis_rota)
    BotaoVerPercurso().add_to(m)

    etapa("Ajustando o enquadramento…")
    if rota:
        pontos = [coord(v) for v in rota + (rota_distancia or [])]
        lats, lons = [p[0] for p in pontos], [p[1] for p in pontos]
        # margem em cima para marcador + rótulo e embaixo para um rótulo
        m.fit_bounds([[min(lats), min(lons)], [max(lats), max(lons)]], padding_top_left=(60, 120),
                     padding_bottom_right=(60, 80))
    else:
        m.fit_bounds([[LAT_MIN, LON_MIN], [LAT_MAX, LON_MAX]])
    return m


# ---- Mapa sem recarregar a cada clique -------------------------------------------------------------------
# O st_folium leva ~5 s para converter este mapa (1.703 casas) em JavaScript, e faz isso em toda execução,
# inclusive quando só se clicou numa casa. Aqui a conversão é feita uma vez por "conteúdo" de mapa
# (fundo, camadas, origem, destino, rotas) e guardada; o clique reaproveita o resultado e o navegador,
# recebendo exatamente os mesmos dados, não redesenha o mapa.
MAPAS_EM_CACHE = 12


@st.cache_resource
def _mapas_convertidos():
    return OrderedDict()


def _envio_do_st_folium():
    """Função que o st_folium usa para mandar o mapa ao navegador, trocada UMA vez (por processo) por uma versão
    que, só na thread que está convertendo, guarda os argumentos em vez de enviá-los. Nas outras threads e fora
    da conversão ela envia normalmente. Assim duas execuções ao mesmo tempo (cliques rápidos) não se atrapalham."""
    atual = streamlit_folium._component_func
    if getattr(atual, "_captura_do_app", False):
        return atual
    local = threading.local()

    def enviar(**argumentos):
        destino_captura = getattr(local, "captura", None)
        if destino_captura is not None:
            destino_captura.update(argumentos)
            return None
        return atual(**argumentos)

    enviar._captura_do_app = True
    enviar.local = local
    streamlit_folium._component_func = enviar
    return enviar


def converter_mapa(mapa, altura, objetos_retornados):
    """Roda o próprio st_folium, mas captura os argumentos que ele mandaria ao navegador em vez de enviá-los."""
    enviar = _envio_do_st_folium()
    capturado = {}
    enviar.local.captura = capturado
    try:
        st_folium(mapa, height=altura, use_container_width=True, returned_objects=objetos_retornados)
    finally:
        enviar.local.captura = None
    if "script" not in capturado:
        raise RuntimeError("o st_folium não gerou o mapa (versão diferente da 0.27.4?)")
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

    return _envio_do_st_folium()(**argumentos, key=chave_componente, on_change=ao_mudar)


@st.fragment
def area_do_mapa(modo, nos, trechos, casas, rua_casa, mostrar, loja, origem, destino, rota, rota_dist, arestas,
                 comparar, colorir):
    """Só este trecho é reexecutado quando se clica no mapa: a barra lateral e o painel não piscam.
    O clique abre a confirmação; o mapa só muda depois de confirmar."""
    chave_mapa = f"mapa-{modo}-{sorted(mostrar.items())}-{origem}-{destino}-{comparar}-{colorir}"
    tratar_clique(st.session_state.get(chave_mapa), chave_mapa, casas)
    conteudo = (versao_dados(), modo, tuple(sorted(mostrar.items())), origem, destino, tuple(rota),
                tuple(rota_dist or ()), colorir)
    desenhar_mapa(conteudo, lambda: construir_mapa(modo, nos, trechos, casas, rua_casa, mostrar, loja, origem,
                                                    destino, rota, rota_dist, arestas, colorir), chave_mapa)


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

**1. Escolha o destino** (barra lateral). A origem é sempre a loja (Luminarie Residence).
- *Endereço*: um campo só, no formato "RUA, número · Bairro". Clique nele e digite parte do nome da rua,
  o número ou o bairro para filtrar. A lista tem só os endereços que existem na base do IBGE (CNEFE 2022).
- *ID do vértice*: digite o ID de qualquer vértice (h45 = casa 45, c104 = centro, e… = esquina).
- *Clique no mapa*: clique sobre uma casa (ponto laranja). Abre uma janela com a casa clicada e as vizinhas
  mais próximas (até 3, com a distância de cada uma ao clique), porque com o mapa afastado as casas ficam
  coladas. Escolha a certa e confirme com **Usar como destino**, ou cancele. Nada muda sem confirmar.
  Se o clique cair longe de qualquer casa (mais de 20 m), aparece um aviso: aproxime o mapa e tente de novo.

A melhor rota é calculada na hora pelo **Dijkstra do grupo** e desenhada no mapa como uma **linha azul
tracejada**, que se move e tem setas (➤) no sentido da loja para o destino. A loja (origem) tem um marcador
verde com carrinho e o destino um marcador vermelho com bandeira, ambos com rótulo. Passe o mouse sobre um trecho da rota para ver distância, inclinação, nível e peso.
Ao lado do mapa aparecem a distância, o custo e os metros em cada nível; abaixo, "Passo a passo da rota".

**Comparar com a rota só por distância** (barra lateral) desenha, numa linha rosa fina, a rota que ignora
os níveis (multiplicador 1,0 em tudo), para ver quando a dificuldade muda o caminho.

**Colorir a rota por nível** (barra lateral) pinta cada trecho da rota com a cor do seu nível, no sentido em que
o entregador passa: verde = fácil, amarelo = moderado, vermelho = difícil. A saída da loja e a chegada na casa
ficam em cinza, porque essas arestas não têm nível (multiplicador fixo 1,0). O nível vem do próprio grafo.

**2. Escolha o fundo do mapa.**
- *Satélite + grafo*: imagem de satélite com o grafo desenhado por cima (ruas em amarelo).
- *Só o grafo (fundo branco)*: apenas o grafo, sem imagem (ruas em azul), bom para ver a estrutura.

**3. Ligue ou desligue camadas**: trechos, arestas rua → casa, esquinas, centros, casas e o ajuste das casas
(traço branco do ponto original do IBGE, em roxo, até o ponto usado no grafo). Marque e desmarque quantas
quiser e clique em **Aplicar camadas**: o mapa é refeito uma vez só, com todas as mudanças juntas.

**4. Explore o mapa.** Arraste para mover, use a roda do mouse ou os botões +/− para dar zoom e
passe o mouse sobre um ponto para ver detalhes (ID e altitude do vértice, comprimento do trecho,
endereço da casa, nível e peso de cada trecho da rota). O marcador verde é a loja e o vermelho é o destino.
Os rótulos de origem e destino ficam do lado oposto ao da rota. Se a loja e o destino estiverem muito perto e os
rótulos ou marcadores cobrirem o percurso, clique em **Ver percurso** (canto superior direito do mapa): os rótulos
somem, os marcadores ficam transparentes e a legenda é recolhida. **Mostrar rótulos** desfaz.

**5. Acompanhe o carregamento.** Quando o mapa precisa ser refeito (novo destino, outro fundo ou
outras camadas), aparece "Montando o mapa…" com um círculo girando; da primeira vez leva alguns segundos.
Clicar numa casa não recarrega o mapa: só abre a confirmação. Voltar a uma combinação já vista é instantâneo.

### Legenda do grafo
O canto inferior esquerdo do mapa tem uma legenda com o que está desenhado no momento (clique no título
para recolher).

| Elemento | O que é |
|---|---|
| Ponto vermelho | **Esquina**: cruzamento ou ponta de rua (OpenStreetMap) |
| Ponto ciano | **Centro**: ponto no meio do quarteirão, um a cada 50 m |
| Ponto laranja | **Casa**: endereço do IBGE, colocado no lote em frente à sua rua |
| Ponto roxo | Coordenada original do IBGE (camada "Ajuste das casas") |
| Linha | **Trecho** de rua entre dois vértices |
| Linha fina | **Aresta rua → casa**: liga o nó de rua à casa (só nesse sentido) |
| Azul tracejado com setas ➤ | **Rota**, no sentido loja → destino |
| Marcador verde com carrinho | **Origem**: a loja |
| Marcador vermelho com bandeira | **Destino** |
| Rosa fino | Rota só por distância (comparação) |
| Verde / amarelo / vermelho / cinza | Trechos da rota por nível, com "Colorir a rota por nível" ligado |

### Níveis de dificuldade (na dica de cada trecho e no painel ao lado do mapa)
| Nível | Critério | Peso |
|---|---|---|
| Fácil | Descida ou plano, inclinação abaixo de 2% | 0,9 × distância |
| Moderado | Subida de 2% a 5% | 1,0 × distância |
| Difícil | Subida acima de 5% | 1,1 × distância |
| Sem nível | Saída da loja ou chegada na casa | distância |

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
        st.info("Dica: **clique numa casa do mapa** para escolhê-la como destino.", icon=":material/touch_app:")
        st.header("Destino")
        st.caption(f"Origem fixa: loja **{LOJA_NOME}** ({LOJA_RUA.title()}, {LOJA_NUMERO}).")
        destino = seletor_destino(casas, grafos[True])

        st.header("Visualização")
        comparar = st.checkbox("Comparar com a rota só por distância", False)
        colorir = st.checkbox("Colorir a rota por nível", False,
                              help="Cada trecho da rota com a cor do seu nível no sentido loja → destino: "
                                   "verde = fácil, amarelo = moderado, vermelho = difícil, cinza = sem nível "
                                   "(saída da loja e chegada na casa).")
        modo = st.radio("Fundo do mapa", [SATELITE, SO_GRAFO])
        # Camadas num formulário: marque/desmarque à vontade e o mapa só é refeito uma vez, ao aplicar.
        with st.form("camadas"):
            st.markdown("**Camadas**")
            mostrar = {
                "trechos": st.checkbox("Trechos (ruas)", True),
                "rua_casa": st.checkbox("Arestas rua → casa", False),
                "esquina": st.checkbox("Esquinas", True),
                "centro": st.checkbox("Centros", True),
                "casas": st.checkbox("Casas", True),
                "ajuste": st.checkbox("Ajuste das casas (IBGE → lote)", False),
            }
            st.form_submit_button("Aplicar camadas", icon=":material/check:", type="primary", width="stretch")
            st.caption("As mudanças só aparecem no mapa depois de clicar em **Aplicar camadas**.")

    origem = LOJA_ID  # toda rota sai da loja (escopo do projeto)
    rota, custo, rota_dist = [], INF, None
    if destino:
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
            elif not rota:
                st.error("Não há rota da loja até esse destino.")
            else:
                painel_rota(rota, custo, rota_dist, arestas)
            with st.expander("Números do grafo"):
                st.write(f"{len(nos)} vértices de rua, {len(casas)} casas e a loja; "
                         f"{len(trechos)} trechos de rua (2 arestas cada), {len(rua_casa)} arestas rua → casa.")

        with col_mapa:
            area_do_mapa(modo, nos, trechos, casas, rua_casa, mostrar, loja, origem, destino, rota, rota_dist,
                         arestas, comparar, colorir)
            if rota:
                with st.expander("Passo a passo da rota"):
                    st.caption(f"{len(rota)} vértices: {' → '.join(rota)}")
                    st.dataframe(resumo_rota(rota, arestas), hide_index=True, width="stretch")


if __name__ == "__main__":
    main()
