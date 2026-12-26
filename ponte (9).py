#!/usr/bin/env python3
"""Ponte ZapData -> Kie.ai -> prévia 30s (refrão) / completa após Pix.
Versão 19/12: aceita o mini-fluxo "GERAR PREVIA" -> fluxo extrator -> Webhook.
Toda chamada que chega é registrada no log do Render ("WEBHOOK RECEBIDO"),
mesmo se vier incompleta, para separar problema da ZapData de problema da ponte.
Servidor: python3 ponte.py servir  -> POST /pedido {telefone, conexao, letra}
"""
import hashlib
import shutil, json, os, re, subprocess, sys, threading, time, unicodedata, urllib.parse, urllib.request, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kie_music import generate, status

ROOT = os.path.dirname(os.path.abspath(__file__))
PEDIDOS = os.path.join(ROOT, "pedidos")
os.makedirs(PEDIDOS, exist_ok=True)

ZAP_BASE = "https://webhook.zapdata.co/functions/v1/public-api"
_cache = {}
_recentes = {}
_lock = threading.Lock()

def zap(metodo, rota, corpo=None):
    chave = os.environ.get("ZAPDATA_API_KEY", "").strip()
    if not chave:
        raise RuntimeError("ZAPDATA_API_KEY não configurada no Render")
    req = urllib.request.Request(ZAP_BASE + rota, method=metodo,
        data=json.dumps(corpo).encode() if corpo is not None else None,
        headers={"Authorization": f"Bearer {chave}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read() or b"{}")

def _lista(resp):
    if isinstance(resp, list): return resp
    for k in ("data", "instances", "flows", "items", "results"):
        if isinstance(resp.get(k), list): return resp[k]
    return []

def descobrir_ids(numero_conexao="977192347", nome_fluxo="AVISO COMPROVANTE"):
    if "ids" in _cache: return _cache["ids"]
    inst = _lista(zap("GET", "/v1/instances"))
    fluxos = _lista(zap("GET", "/v1/flows"))
    print("instancias:", json.dumps(inst)[:800], flush=True)
    print("fluxos:", json.dumps(fluxos)[:800], flush=True)
    iid = next((str(i.get("id")) for i in inst
                if str(i.get("phone", "")).endswith(str(numero_conexao)[-4:])
               ), None)
    fluxo = next((f for f in fluxos
                  if nome_fluxo.lower() in str(f.get("name", "")).lower()), None)
    fid = str(fluxo.get("id")) if fluxo else None
    if not iid and fluxo and fluxo.get("instance_ids"):
        iid = str(fluxo["instance_ids"][0])
    if not iid:
        raise RuntimeError(f"instancia nao encontrada (fluxo={fid})")
    # O fid (fluxo "ENTREGAR PREVIA" da rota antiga) NAO e usado em nenhum
    # envio: a entrega vai por zapdata_send_message com o channel_id (iid).
    # Exigir o fid derrubava a entrega em 21/12 (a API devolve flows=[]).
    _cache["ids"] = (iid, fid)
    return iid, fid

# ---------- medidor de cota do MCP (v17, pedido dele) ----------
# A ZapData nao mostra a cota restante: o unico aviso dela e o erro
# quando ja acabou. Como a credencial do MCP e so da ponte, a ponte
# CONTA as proprias chamadas por ferramenta e avisa o Vinicius no
# WhatsApp dele ANTES de acabar (350 e 450 de 500) e na hora que acaba.
_COTA_ARQ = os.path.join(PEDIDOS, "_cota.json")
_COTA_LIMITE = 500
_COTA_AVISOS = (350, 450)
_COTA_FONE = "5521966756957"  # numero de teste do Vinicius
_ALERTANDO = [False]

def _cota_estado():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    hoje = datetime.now(ZoneInfo("America/Sao_Paulo")).strftime("%Y-%m-%d")
    try:
        est = json.load(open(_COTA_ARQ)) if os.path.exists(_COTA_ARQ) else {}
    except Exception:
        est = {}
    if est.get("dia") != hoje:
        est = {"dia": hoje, "contagem": {}, "avisos": {}}
    return est

def _contar_cota(ferramenta, idx=0):
    # v19: conta por ferramenta E por credencial da piscina. Os avisos de
    # 350/450 so disparam na ULTIMA credencial (nas reservas, o rodizio
    # resolve sozinho e nao adianta alarmar). O aviso de "fim" sai de
    # _alertar_fim, chamado quando a piscina inteira esgota.
    try:
        est = _cota_estado()
        n = est["contagem"].get(ferramenta, 0) + 1
        est["contagem"][ferramenta] = n
        por_token = est.setdefault("por_token", {})
        chave = str(ferramenta) + "#" + str(idx)
        nt = por_token.get(chave, 0) + 1
        por_token[chave] = nt
        avisos = est["avisos"].setdefault(ferramenta, [])
        disparar = None
        if idx >= len(_POOL) - 1:
            for marca in _COTA_AVISOS:
                if nt >= marca and (str(marca) + "#" + str(idx)) not in avisos:
                    avisos.append(str(marca) + "#" + str(idx))
                    disparar = marca
        json.dump(est, open(_COTA_ARQ, "w"), ensure_ascii=False)
        if disparar is not None:
            _alertar_cota(ferramenta, nt, disparar)
    except Exception as e:
        print("cota: erro ao contar", e, flush=True)

def _alertar_fim(ferramenta):
    # A piscina esgotou pra essa ferramenta: avisa UMA vez no dia.
    try:
        est = _cota_estado()
        avisos = est["avisos"].setdefault(ferramenta, [])
        if "fim" in avisos:
            return
        avisos.append("fim")
        json.dump(est, open(_COTA_ARQ, "w"), ensure_ascii=False)
        nt = (est.get("por_token") or {}).get(
            str(ferramenta) + "#" + str(max(0, len(_POOL) - 1)), _COTA_LIMITE)
        _alertar_cota(ferramenta, nt, "fim")
    except Exception as e:
        print("cota: erro ao alertar fim", e, flush=True)

def _alertar_cota(ferramenta, n, marca):
    if _ALERTANDO[0]:
        return
    _ALERTANDO[0] = True
    def _envia():
        try:
            iid, _fid = descobrir_ids("977192347")
            if marca == "fim":
                texto = ("⛔ Wheslley, a cota diária da ferramenta " + str(ferramenta) +
                         " da ZapData ACABOU em TODAS as credenciais da piscina (" + str(n) +
                         "/" + str(_COTA_LIMITE) + " na última). A ponte parou de ler as "
                         "conversas: prévia nova não sai até a cota virar (amanhã) ou você "
                         "adicionar mais uma credencial.")
            elif marca == "ultima_reserva":
                texto = ("⚠️ Wheslley, a ponte trocou sozinha pra ÚLTIMA credencial reserva "
                         "(" + str(len(_POOL)) + " de " + str(len(_POOL)) + ") na ferramenta " +
                         str(ferramenta) + ". As entregas continuam normais, mas se essa "
                         "acabar, para tudo até meia-noite ou você adicionar mais uma credencial.")
            else:
                texto = ("⚠️ Wheslley, atenção à cota: a ferramenta " + str(ferramenta) +
                         " da ZapData já usou " + str(n) + " de " + str(_COTA_LIMITE) +
                         " chamadas hoje. Se bater o limite, a ponte para de ler as "
                         "conversas até amanhã — te aviso de novo se acabar.")
            mcp("tools/call", {"name": "zapdata_send_message", "arguments": {
                "phone": _COTA_FONE, "channel_id": iid, "type": "text", "text": texto}})
            print("cota: alerta enviado", ferramenta, marca, n, flush=True)
        except Exception as e:
            print("cota: erro ao alertar", e, flush=True)
        finally:
            _ALERTANDO[0] = False
    threading.Thread(target=_envia, daemon=True).start()

# ---------- v19: piscina de credenciais com rodizio automatico ----------
# Pedido dele: nao trocar credencial na mao toda vez que a cota estoura.
# A ponte le os tokens das variaveis ZAPDATA_MCP_TOKEN, _2, _3... e,
# quando uma ferramenta bate o limite numa credencial, roda SOZINHA pra
# proxima e tenta de novo — sem deploy, sem parar de entregar. O indice
# e por ferramenta (a cota tambem e) e zera na virada do dia (SP).
def _pool_tokens():
    toks = []
    for nome in ("ZAPDATA_MCP_TOKEN", "ZAPDATA_MCP_TOKEN_2", "ZAPDATA_MCP_TOKEN_3",
                 "ZAPDATA_MCP_TOKEN_4", "ZAPDATA_MCP_TOKEN_5", "ZAPDATA_MCP_TOKEN_6"):
        v = (os.environ.get(nome) or "").strip()
        if v:
            toks.append(v)
    return toks

_POOL = _pool_tokens()
_POOL_ARQ = os.path.join(PEDIDOS, "_pool.json")

def _pool_estado():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    hoje = datetime.now(ZoneInfo("America/Sao_Paulo")).strftime("%Y-%m-%d")
    try:
        est = json.load(open(_POOL_ARQ)) if os.path.exists(_POOL_ARQ) else {}
    except Exception:
        est = {}
    if est.get("dia") != hoje:
        est = {"dia": hoje, "idx": {}}
    return est

def _pool_idx(ferramenta):
    est = _pool_estado()
    try:
        return min(int((est.get("idx") or {}).get(ferramenta or "_", 0)),
                   max(0, len(_POOL) - 1))
    except Exception:
        return 0

def _pool_token(ferramenta):
    if not _POOL:
        return ""
    return _POOL[_pool_idx(ferramenta)]

def _pool_rodar(ferramenta):
    """Avanca a ferramenta pra proxima credencial. True = trocou;
    False = piscina acabou pra essa ferramenta."""
    est = _pool_estado()
    idxs = est.setdefault("idx", {})
    atual = int(idxs.get(ferramenta or "_", 0))
    if atual + 1 >= len(_POOL):
        return False
    idxs[ferramenta or "_"] = atual + 1
    try:
        json.dump(est, open(_POOL_ARQ, "w"), ensure_ascii=False)
    except Exception:
        pass
    print("rodizio:", ferramenta, "-> credencial", atual + 2, "de", len(_POOL), flush=True)
    if atual + 1 == len(_POOL) - 1 and len(_POOL) > 1:
        _alertar_cota(ferramenta, atual + 1, "ultima_reserva")
    return True

MCP_URL = "https://webhook.zapdata.co/functions/v1/mcp"
_mcp_id = [0]
_QUOTA_ATE = {}

def _resp_de_texto(texto):
    for linha in str(texto or "").splitlines():
        if linha.startswith("data:"):
            try:
                return json.loads(linha[5:].strip())
            except Exception:
                return {}
    try:
        return json.loads(texto or "{}")
    except Exception:
        return {}

def _limite_real(resp):
    """v32 (correcao da madrugada de 23/12 na ponte do W Santo, wsanto-4):
    limite de cota SO vale se o erro vier no canal de erro da resposta
    (o 'error' do JSON-RPC ou um texto curto de erro da ferramenta).
    A versao antiga procurava 'limite di' no texto cru da resposta
    inteira — e o conteudo de uma conversa de cliente (recado de banco,
    'limite do cartao', comprovante...) disparava o rodizio das 4
    credenciais e a pausa de 1h a toa, cegando a ponte: toda leitura
    voltava vazia e nenhum pedido novo registrava, mesmo com ficha
    perfeita e Pix pago. O mesmo defeito existia nesta ponte."""
    if not isinstance(resp, dict):
        return False
    erro = resp.get("error")
    if erro and "limite di" in json.dumps(erro, ensure_ascii=False).lower():
        return True
    bruto = _texto_mcp(resp)
    if "limite di" not in bruto.lower():
        return False
    # Se o texto da ferramenta e um DADO de verdade (conversa, lista de
    # contatos, confirmacao de envio), nunca e erro de cota — por mais
    # que o conteudo fale de limite.
    try:
        dados = json.loads(bruto)
    except Exception:
        dados = None
    if isinstance(dados, dict) and any(k in dados for k in
            ("mensagens", "contatos", "enviado", "message_id", "contact_id")):
        return False
    return len(bruto) < 2000

def mcp(metodo, params=None):
    # v19: o token vem da piscina (_pool_token), resolvido por chamada
    if not _POOL:
        raise RuntimeError("ZAPDATA_MCP_TOKEN não configurado no Render")
    ferramenta = ""
    if metodo == "tools/call" and isinstance(params, dict):
        ferramenta = str(params.get("name") or "")
    if ferramenta and time.time() < _QUOTA_ATE.get(ferramenta, 0):
        # Cota diaria dessa ferramenta estourou (visto em 21/12): nao
        # martela a ZapData — devolve vazio ate poder tentar de novo.
        # Cada ferramenta tem a sua cota: o envio segue funcionando.
        return {"result": {"content": [{"type": "text", "text": "{}"}]}}
    limite = False
    idx_usado = _pool_idx(ferramenta)
    resp = {}
    while True:
        _mcp_id[0] += 1
        corpo = {"jsonrpc": "2.0", "id": _mcp_id[0], "method": metodo, "params": params or {}}
        req = urllib.request.Request(MCP_URL, method="POST", data=json.dumps(corpo).encode(),
            headers={"Authorization": f"Bearer {_pool_token(ferramenta)}", "Content-Type": "application/json",
                     "Accept": "application/json, text/event-stream"})
        with urllib.request.urlopen(req, timeout=60) as r:
            texto = r.read().decode()
        resp = _resp_de_texto(texto)
        limite = bool(ferramenta and _limite_real(resp))
        # v32 (2a parte da correcao de 23/12): erro de verdade da
        # ferramenta (payload de erro, ex.: credencial sem permissao ou
        # invalida) tambem roda a piscina — e fica ESCRITO no log. A
        # versao antiga engolia o erro em silencio e devolvia vazio pra
        # sempre: se uma credencial nasceu errada, toda leitura por ela
        # voltava vazia sem deixar rastro.
        erro_tool = False
        if ferramenta and not limite:
            try:
                dados_tool = json.loads(_texto_mcp(resp))
            except Exception:
                dados_tool = None
            if isinstance(dados_tool, dict) and ("error" in dados_tool or "erro" in dados_tool):
                erro_tool = True
        if (limite or erro_tool) and _pool_rodar(ferramenta):
            if erro_tool and not limite:
                print("mcp: erro em", ferramenta,
                      "— trocando de credencial:", _texto_mcp(resp)[:160], flush=True)
            # a chamada que estourou contou na credencial antiga; a nova
            # tentativa sai pela credencial seguinte, sem troca manual
            _contar_cota(ferramenta, idx_usado)
            idx_usado = _pool_idx(ferramenta)
            continue
        if erro_tool:
            print("mcp: erro em", ferramenta,
                  "em TODAS as credenciais:", _texto_mcp(resp)[:200], flush=True)
        break
    if ferramenta:
        _contar_cota(ferramenta, idx_usado)
    if limite:
        # v32: pausa curta (5 min), nao 1h — se a cota virar ou o
        # alarme tiver sido falso, a ponte volta sozinha em minutos
        # em vez de cegar a noite inteira.
        _QUOTA_ATE[ferramenta] = time.time() + 300
        print("QUOTA MCP ESGOTADA:", ferramenta,
              "— chamadas dessa ferramenta pausadas por 5 min", flush=True)
        _alertar_fim(ferramenta)
    return resp

def _enviar_audio(tel, conexao, url, texto):
    iid, _fid = descobrir_ids(conexao or "977192347")
    # Áudio de WhatsApp não carrega legenda: o texto que ia junto era
    # engolido (visto em 21/12, prévia chegou sem o empurrão do Pix).
    # Manda o áudio e, logo depois, o texto como mensagem separada.
    resp = mcp("tools/call", {"name": "zapdata_send_message", "arguments": {
        "phone": tel, "channel_id": iid, "type": "audio",
        "media_url": url, "text": ""}})
    if texto:
        time.sleep(1)
        resp_texto = mcp("tools/call", {"name": "zapdata_send_message", "arguments": {
            "phone": tel, "channel_id": iid, "type": "text",
            "text": texto}})
        print("entrega texto mcp", tel, json.dumps(resp_texto)[:300], flush=True)
    return resp

def _valor_fmt(v):
    try:
        s = f"{float(v):,.2f}"
        return s.replace(",", "X").replace(".", ",").replace("X", ".")
    except Exception:
        return str(v)

def entregar_previa(pedido, pid, previa_url):
    tel = "".join(c for c in str(pedido.get("telefone") or pedido.get("phone") or "") if c.isdigit())
    if not tel:
        print("sem telefone, prévia não disparada", pid, flush=True); return False
    if len(tel) <= 11: tel = "55" + tel
    texto = "Sua prévia chegou! 🎶 Ouça os 30 segundos da sua música:"
    valor = pedido.get("valor")
    chave = str(pedido.get("chave_pix") or "").strip()
    fav = str(pedido.get("favorecido") or "").strip()
    if valor and chave:
        texto = ("Sua prévia chegou! 🎶 Ouça os 30 segundos da sua música.\n\n"
                 f"Gostou? Pra receber a música COMPLETA é só fazer o Pix de R$ {_valor_fmt(valor)} "
                 f"na chave {chave}" + (f" (favorecido {fav})" if fav else "") +
                 " e mandar o comprovante aqui que eu te entrego na hora ❤️")
    resp = _enviar_audio(tel, pedido.get("conexao", "977192347"), previa_url, texto)
    print("entrega audio mcp", pid, tel, json.dumps(resp)[:500], flush=True)
    return True

def entregar_completa(d, pid):
    """Envia a música completa (já gerada e guardada) após o Pix conferido.
    v23: OPCAO 5 com as 4 versoes geradas entrega as 4, uma por estilo,
    com ~50s entre envios (regra dele: espacar musica pronta)."""
    tel = "".join(c for c in str(d.get("telefone") or "") if c.isdigit())
    if len(tel) <= 11: tel = "55" + tel
    base = d.get("base_url") or "https://ponte-musica-ws.onrender.com"
    pasta = os.path.join(PEDIDOS, pid)
    if _eh_opcao5(d) and all(os.path.exists(os.path.join(pasta, f"versao{k}.mp3"))
                             for k in (1, 2, 3, 4)):
        estilos = d.get("estilos_lista") or []
        if len(estilos) < 4:
            base_estilos = _estilos_lista(d.get("estilo")) or ["Versão"]
            estilos = [base_estilos[min(k, len(base_estilos) - 1)] for k in range(4)]
        for k in range(4):
            rotulo = str(estilos[k])[:1].upper() + str(estilos[k])[1:]
            if k == 0:
                texto = ("🎉✅ SUA MÚSICA FOI ENTREGUE! Aqui estão as 4 versões da sua "
                         f"música ❤️🎶 Versão 1 — {rotulo}:")
            else:
                texto = f"Versão {k + 1} — {rotulo} 🎶"
            resp = _enviar_audio(tel, d.get("conexao", "977192347"),
                                 f"{base}/versao{k + 1}/{pid}.mp3", texto)
            print("entrega opcao5 mcp", pid, "versao", k + 1, json.dumps(resp)[:300], flush=True)
            if k < 3:
                time.sleep(50)
        return True
    resp = _enviar_audio(tel, d.get("conexao", "977192347"),
                         f"{base}/completa/{pid}.mp3",
                         "🎉✅ SUA MÚSICA FOI ENTREGUE! Essa é a sua música COMPLETA ❤️🎶 Obrigado pela confiança!")
    print("entrega completa mcp", pid, tel, json.dumps(resp)[:400], flush=True)
    pacote_up = str(d.get("pacote") or "").upper()
    if ("DUAS" in pacote_up or "QUATRO" in pacote_up) and \
            os.path.exists(os.path.join(PEDIDOS, pid, "completa2.mp3")):
        resp2 = _enviar_audio(tel, d.get("conexao", "977192347"),
                              f"{base}/completa2/{pid}.mp3",
                              "E aqui a versão 2 da sua música 🎶")
        print("entrega completa2 mcp", pid, tel, json.dumps(resp2)[:400], flush=True)
    return True

TESTE_FONE = "5521966756957"

def _texto_mcp(resp):
    try:
        partes = resp["result"]["content"]
        return "\n".join(p.get("text", "") for p in partes if isinstance(p, dict))
    except Exception:
        return json.dumps(resp, ensure_ascii=False)

def teste_leitura():
    """Teste SOMENTE LEITURA (20/12): a ponte consegue achar o contato pelo
    telefone e ler a conversa dele via MCP? Fone fixo de teste, sem parametros."""
    saida = {"fone_teste": TESTE_FONE}
    r1 = mcp("tools/call", {"name": "zapdata_crm_contacts",
                            "arguments": {"search": TESTE_FONE, "limit": 5}})
    t1 = _texto_mcp(r1)
    saida["crm_resposta"] = t1[:1200]
    cid = None
    try:
        contatos = json.loads(t1).get("contatos", [])
        iguais = [c for c in contatos if str(c.get("telefone", "")) == TESTE_FONE]
        if iguais:
            esc = next((c for c in iguais if c.get("conexao") == "Music Studio"), iguais[0])
            cid = esc.get("contact_id")
    except Exception as e:
        saida["crm_parse_erro"] = str(e)
    if not cid:
        saida["veredito"] = "contato NAO encontrado pela busca"
        return saida
    saida["contact_id"] = cid
    r2 = mcp("tools/call", {"name": "zapdata_conversation_get",
                            "arguments": {"contact_id": cid, "limit": 50}})
    t2 = _texto_mcp(r2)
    up = t2.upper()
    saida["conversa_caracteres"] = len(t2)
    saida["conversa_resposta"] = t2[:2500]
    saida["tem_ficha"] = ("PACOTE" in up and "ESTILO" in up)
    saida["tem_letra"] = ("[INTRO]" in up or "[VERSO]" in up or "[REFR" in up)
    saida["veredito"] = "leu a conversa do contato"
    return saida

def _mcp_json(resp):
    try:
        return json.loads(_texto_mcp(resp))
    except Exception:
        return {}

def _eh_letra_cliente(t):
    """Um texto DO CLIENTE tem cara de letra pronta? (Opcao 2: ele manda a
    letra dele, com secoes Verso/Refrao, em vez de contar a historia.)"""
    if len(t) < 200 or (t.count("\n") + 1) < 5:
        return False
    up = t.upper()
    if "PACOTE" in up or "PAGAMENTO" in up or "COMPROVANTE" in up or "R$" in t:
        return False
    return bool(re.search(r"(?im)^\s*[*_\[]*\s*(VERSO|REFR[ÃA]O|INTRO|PONTE|FINAL|CORO)\b", t))

def _fone_digitos(s):
    return "".join(c for c in str(s or "") if c.isdigit())

def _fone_contato(c):
    return _fone_digitos(c.get("telefone") or c.get("phone") or c.get("numero"))

CACHE_ARQ = os.path.join(PEDIDOS, "_contatos_cache.json")

def _cache_contato(tel):
    alvo = _fone_digitos(tel)
    if len(alvo) <= 11:
        alvo = "55" + alvo
    try:
        cache = json.load(open(CACHE_ARQ)) if os.path.exists(CACHE_ARQ) else {}
    except Exception:
        cache = {}
    info = cache.get(alvo)
    if info and info.get("cid"):
        return {"contact_id": info["cid"], "telefone": alvo,
                "conexao": info.get("conexao", "")}
    return None

def _cache_gravar(tel, cid, conexao=""):
    if not tel or not cid:
        return
    alvo = _fone_digitos(tel)
    if len(alvo) <= 11:
        alvo = "55" + alvo
    try:
        cache = json.load(open(CACHE_ARQ)) if os.path.exists(CACHE_ARQ) else {}
    except Exception:
        cache = {}
    cache[alvo] = {"cid": cid, "conexao": conexao or ""}
    try:
        json.dump(cache, open(CACHE_ARQ, "w"), ensure_ascii=False)
    except Exception:
        pass

def _achar_contato(tel, conexao=""):
    """Acha o contato do telefone SEM depender do formato gravado:
    compara so os digitos, tenta a busca e, se ela nao trouxer o numero,
    a listagem geral (a mesma que a descoberta usa). Antes de tudo,
    o CACHE local (v16): quem ja foi achado uma vez nao gasta cota."""
    alvo = _fone_digitos(tel)
    if len(alvo) <= 11:
        alvo = "55" + alvo
    esc = _cache_contato(alvo)
    if esc:
        if not conexao:
            return esc
        if esc.get("conexao") and esc.get("conexao") != conexao:
            print("contato: cache ignorado (conexao diferente)", alvo,
                  esc.get("conexao"), "->", conexao, flush=True)
        else:
            # v36: com conexao pedida, o cache pode guardar o contato de
            # um segmento MORTO do mesmo numero (gravado pela regra antiga,
            # a de "mais mensagens"); nao confiar cegamente — a busca
            # abaixo roda e a recencia decide; se o vencedor for outro
            # contato, o _cache_gravar do caminho de busca sobrescreve.
            print("contato: cache nao usado (buscando a conversa viva)",
                  alvo, esc.get("contact_id"), flush=True)
    def _recencia_registro(c):
        v = str(c.get("ultima_mensagem_em") or "")
        ts = _ts_sp(v)
        return (ts if ts is not None else -1.0, v)
    def _bate(contatos):
        iguais = [c for c in contatos if _fone_contato(c) in (alvo, alvo[2:])]
        if not iguais:
            return None
        if len(iguais) == 1:
            return iguais[0]
        pool = [c for c in iguais
                if conexao and c.get("conexao") == conexao]
        if len(pool) == 1:
            return pool[0]
        if pool:
            # v36: 2+ contatos do mesmo numero NA conexao pedida — vale a
            # conversa VIVA (atividade mais recente), nao a com mais
            # mensagens: um segmento morto pode ter centenas de mensagens
            # paradas e escondia a conversa atual do cliente.
            chaves = [_recencia_registro(c) for c in pool]
            maior = max(chaves)
            if maior[0] >= 0 and chaves.count(maior) == 1:
                viva = pool[chaves.index(maior)]
                print("contato: escolhida a conversa mais recente",
                      alvo, viva.get("contact_id"),
                      viva.get("ultima_mensagem_em"), flush=True)
                return viva
            melhor, melhor_chave = None, None
            for c in pool[:4]:
                cid = c.get("contact_id")
                msgs = _ler_msgs(cid) if cid else []
                ult = _ts_sp(msgs[-1].get("em")) if msgs else None
                chave = (ult if ult is not None else -1.0, len(msgs))
                if melhor_chave is None or chave > melhor_chave:
                    melhor, melhor_chave = c, chave
            if melhor is not None:
                print("contato: escolhida a conversa mais recente",
                      alvo, melhor.get("contact_id"), melhor_chave,
                      flush=True)
                return melhor
            return pool[0]
        pool = iguais
        melhor, melhor_n = None, -1
        for c in pool[:4]:
            cid = c.get("contact_id")
            n = len(_ler_msgs(cid)) if cid else -1
            if n > melhor_n:
                melhor, melhor_n = c, n
        if melhor is not None:
            print("contato: escolhida a conversa com mais mensagens",
                  alvo, melhor.get("contact_id"), melhor_n, flush=True)
            return melhor
        return pool[0]
    vistos = []
    for termo in (alvo, alvo[2:]):
        r = mcp("tools/call", {"name": "zapdata_crm_contacts",
                               "arguments": {"search": termo, "limit": 10}})
        contatos = _mcp_json(r).get("contatos", [])
        vistos += [_fone_contato(c) for c in contatos]
        esc = _bate(contatos)
        if esc:
            _cache_gravar(alvo, esc.get("contact_id"), esc.get("conexao"))
            return esc
    offset = 0
    while offset <= 300:
        r = mcp("tools/call", {"name": "zapdata_crm_contacts",
                               "arguments": {"limit": 100, "offset": offset}})
        contatos = _mcp_json(r).get("contatos", [])
        if not contatos:
            break
        esc = _bate(contatos)
        if esc:
            print("contato achado via LISTAGEM", alvo, esc.get("contact_id"), flush=True)
            _cache_gravar(alvo, esc.get("contact_id"), esc.get("conexao"))
            return esc
        vistos += [_fone_contato(c) for c in contatos]
        if len(contatos) < 100:
            break
        offset += len(contatos)
    print("contato NAO achado de jeito nenhum", alvo,
          "telefones vistos (amostra):", vistos[:8], flush=True)
    return None

def _ler_msgs(cid, desde=0):
    msgs = []
    offset = desde
    while True:
        r2 = mcp("tools/call", {"name": "zapdata_conversation_get",
                                "arguments": {"contact_id": cid, "limit": 100, "offset": offset}})
        lote = _mcp_json(r2).get("mensagens", [])
        if not lote:
            break
        msgs.extend(lote)
        if len(lote) < 100 or offset >= 600:
            break
        offset += len(lote)
    return msgs

def montar_da_conversa(pedido):
    """Rota nova (20/12): o webhook chega so com o telefone; a ponte le a
    conversa do cliente via MCP e monta a ficha (PACOTE/VALOR/ESTILO/VOZ/LETRA)
    sem o bloco de IA da ZapData. Retorna True se montou."""
    tel = "".join(c for c in str(pedido.get("telefone") or pedido.get("phone") or "") if c.isdigit())
    if not tel:
        return False
    if len(tel) <= 11:
        tel = "55" + tel
    pedido["telefone"] = tel
    cid = str(pedido.get("_contact_id") or "")
    if cid:
        print("montar: usando o contact_id que veio no webhook", cid, flush=True)
    else:
        esc = _achar_contato(tel, str(pedido.get("conexao") or ""))
        if not esc:
            print("montar_da_conversa: contato nao achado", tel, flush=True)
            return False
        cid = esc.get("contact_id")
    if not cid:
        return False
    msgs = _ler_msgs(cid)
    print("montar_da_conversa: mensagens lidas", len(msgs), tel, flush=True)
    textos = [str(m.get("texto") or "") for m in msgs
              if m.get("tipo") == "text" and m.get("de") in ("atendente", "automacao")]
    ficha = None
    ficha_i = -1
    for i, t in enumerate(textos):
        up = t.upper()
        if "PACOTE" in up and "ESTILO" in up:
            ficha = t  # fica a ultima: o pedido mais recente
            ficha_i = i
    if not ficha:
        print("montar_da_conversa: sem ficha na conversa", tel, flush=True)
        return False
    # Formato atual da ficha da atendente (21/12): "ESTILO MUSICAL: Sertanejo",
    # "VOZ: Masculina", "FICHA - Carol". A letra NAO vem dentro da ficha:
    # ela e uma mensagem separada da atendente, enviada antes da ficha.
    def _linha(padrao, texto):
        mm = re.search(padrao, texto, re.I | re.M)
        return mm.group(1).strip().strip("*").strip() if mm else ""
    estilo = (_linha(r"ESTILO\s+MUSICAL\s*:\s*(.+)", ficha)
              or _linha(r"ESTILO\s*:\s*(.+)", ficha))
    voz = _linha(r"VOZ\s*:\s*(.+)", ficha)
    nome = _linha(r"FICHA\s*[—\-–]\s*(.+)", ficha)
    if not estilo:
        print("montar_da_conversa: ficha sem estilo", tel, flush=True)
        return False
    letra = ""
    m = re.search(r"(?is)LETRA\s*:\s*(.+)$", ficha)
    if m and len(m.group(1).strip()) >= 80:
        letra = m.group(1).strip()
    else:
        # Regra dele (21/12): a letra que vale e a ULTIMA versao enviada
        # antes da ficha. O cliente pode corrigir a letra varias vezes e
        # so a ultima foi aprovada; escolher a "maior/mais completa" (como
        # era) podia ressuscitar uma versao antiga ja corrigida.
        for t in textos[:ficha_i]:
            up = t.upper()
            if "PACOTE" in up or "PAGAMENTO" in up or "COMPROVANTE" in up or "R$" in t:
                continue
            linhas = t.count("\n") + 1
            if len(t) < 200 or linhas < 5:
                continue
            letra = t.strip()  # fica a ultima candidata: a versao aprovada
    if not letra:
        # Opcao 2: a letra e do CLIENTE (ele mandou a letra pronta e a
        # atendente nao devolveu formatada). Procura nas mensagens DELE,
        # antes da ficha, um texto com cara de letra (secoes Verso/Refrao).
        ficha_full = -1
        for j, mm2 in enumerate(msgs):
            tt = str(mm2.get("texto") or "")
            if (mm2.get("tipo") == "text" and mm2.get("de") in ("atendente", "automacao")
                    and "PACOTE" in tt.upper() and "ESTILO" in tt.upper()):
                ficha_full = j
        for mm2 in msgs[:ficha_full if ficha_full >= 0 else len(msgs)]:
            if mm2.get("tipo") != "text" or mm2.get("de") != "cliente":
                continue
            tt = str(mm2.get("texto") or "")
            if _eh_letra_cliente(tt):
                letra = tt.strip()  # fica a ultima dele
        if letra:
            print("montar_da_conversa: letra do CLIENTE (opcao 2)", tel, flush=True)
    if not letra:
        print("montar_da_conversa: sem letra na conversa", tel, flush=True)
        return False
    pedido["letra"] = letra
    pedido["estilo"] = estilo
    if voz:
        pedido["voz"] = voz
    if nome:
        pedido["titulo"] = "Para " + nome
    pacote_txt = _linha(r"Pacote\s*:\s*(.+)", ficha)
    if pacote_txt:
        pedido["pacote"] = pacote_txt
    bruto = (_linha(r"Total\s*:\s*R\$\s*([\d\.,]+)", ficha)
             or _linha(r"R\$\s*([\d\.,]+)", pacote_txt or ficha))
    if bruto:
        try:
            pedido["valor"] = float(bruto.replace(".", "").replace(",", "."))
        except Exception:
            pass
    chave_pix = _linha(r"Chave Pix\s*:\s*(.+)", ficha)
    if chave_pix:
        pedido["chave_pix"] = chave_pix
    fav = _linha(r"Favorecido\s*:\s*(.+)", ficha)
    if fav:
        pedido["favorecido"] = fav
    vfotos = _video_fotos_de(pacote_txt or "", ficha, pedido.get("valor"))
    if vfotos:
        pedido["video_fotos"] = vfotos
    pedido["_contact_id"] = cid
    pedido["_total_msgs"] = len(msgs)
    if not pedido.get("conexao"):
        pedido["conexao"] = esc.get("conexao") or "Music Studio"
    print("montar_da_conversa: ficha montada", tel,
          "| estilo", estilo, "| voz", voz or "?", "| letra chars", len(letra), flush=True)
    return True

def baixar(url, destino):
    with urllib.request.urlopen(url, timeout=120) as r, open(destino, "wb") as f:
        f.write(r.read())

def cortar_previa(completa, previa, duracao=30):
    try:
        total = float(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", completa]).decode().strip())
    except Exception:
        total = 120
    inicio = max(0, min(total * 0.3, total - duracao))
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(inicio), "-t", str(duracao),
                    "-i", completa, "-codec:a", "libmp3lame", "-q:a", "4", previa], check=True)

# ---------- leitura flexível do que a ZapData manda ----------
def _textos(obj, out=None):
    out = [] if out is None else out
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values(): _textos(v, out)
    elif isinstance(obj, list):
        for v in obj: _textos(v, out)
    return out

def _achar_chave(obj, nomes):
    """Procura telefone/ficha em qualquer nível do JSON recebido."""
    achados = []
    def anda(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if str(k).lower().replace("-", "_") in nomes and v not in (None, ""):
                    achados.append(v)
                anda(v)
        elif isinstance(o, list):
            for v in o: anda(v)
    anda(obj)
    return achados

def normalizar(dados, query=None):
    pedido = {}
    if query:
        pedido.update({k: v[0] if isinstance(v, list) and v else v for k, v in query.items()})
    if isinstance(dados, dict):
        pedido.update(dados)
        # recipientes comuns da ZapData: variables / flow_variables / data / payload
        for caixa in ("variables", "flow_variables", "data", "payload", "body"):
            inner = dados.get(caixa)
            if isinstance(inner, dict):
                for k, v in inner.items():
                    pedido.setdefault(k, v)
        for caixa in ("lead", "contact", "contato", "cliente"):
            inner = dados.get(caixa)
            if isinstance(inner, dict):
                if inner.get("id"):
                    pedido.setdefault("_contact_id", inner["id"])
                for campo in ("telefone", "phone", "numero", "whatsapp", "telefone_br", "name", "nome"):
                    if inner.get(campo):
                        pedido.setdefault(campo, inner[campo])
        ai = dados.get("ai")
        if isinstance(ai, dict) and ai.get("response"):
            pedido.setdefault("letra", ai["response"])
        elif isinstance(ai, str):
            pedido.setdefault("letra", ai)
    # telefone pode estar aninhado em qualquer lugar
    if not any(pedido.get(c) for c in ("telefone", "phone", "numero", "whatsapp")):
        for cand in _achar_chave(dados, {"telefone", "phone", "numero", "whatsapp", "telefone_br", "phone_number"}):
            if str(cand).strip():
                pedido["telefone"] = cand; break
    # a ficha (PACOTE:/LETRA:) pode vir em qualquer campo de texto
    letra_atual = str(pedido.get("letra") or "")
    if "PACOTE" not in letra_atual.upper() or "LETRA" not in letra_atual.upper():
        for cand in _textos(dados):
            up = cand.upper()
            if "PACOTE" in up and "LETRA" in up and len(cand) > len(letra_atual):
                pedido["letra"] = cand; break
    if not pedido.get("letra"):
        for cand in _achar_chave(dados, {"ai_response", "response", "resposta", "ficha", "lyrics", "letra"}):
            if str(cand).strip():
                pedido["letra"] = cand; break
    return pedido

def _campo(texto, nome):
    m = re.search(r"(?i)(?:^|[\n\r|;•·>*-])\s*" + nome + r"\s*:\s*([^\n\r|;]+)", texto)
    return m.group(1).strip().strip("*").strip() if m else None

def _ficha(pedido):
    texto = str(pedido.get("letra") or "").replace("```", "").strip()
    print("pedido recebido chaves", list(pedido.keys()),
          "letra_inicio", texto[:300].replace("\n", " | "),
          "flow_variables", json.dumps(pedido.get("flow_variables"))[:800],
          "contact", json.dumps(pedido.get("contact"))[:400], flush=True)
    if not texto:
        raise RuntimeError("letra vazia: ai.response nao veio, geracao cancelada")
    m = re.search(r"(?is)LETRA\s*:\s*(.+)$", texto)
    if m:
        cabeca = texto[:m.start()]
        for chave in ("pacote", "valor", "estilo", "voz"):
            val = _campo(cabeca, chave)
            if val: pedido[chave] = val
        pedido["letra"] = m.group(1).strip().strip("*")
    if not pedido.get("estilo"):
        raise RuntimeError("ficha sem ESTILO, geracao cancelada: " + texto[:200])
    if not pedido.get("letra"):
        raise RuntimeError("ficha sem LETRA, geracao cancelada")
    voz = str(pedido.get("voz", "")).lower() or texto.lower()
    if "dueto" in voz:
        pedido["estilo"] = str(pedido.get("estilo", "pop")) + ", dueto masculino e feminino, male and female duet vocals"
        pedido["voz"] = "m"
    elif "femin" in voz:
        pedido["voz"] = "f"
    else:
        pedido["voz"] = "m"
    return pedido

def _normalizar_voz(pedido):
    """v21: normaliza a voz pro formato do Kie ("m"/"f") no pedido.
    O caminho direto (_parse_ficha) guarda a voz crua da ficha ("FEMININA")
    e o Kie, recebendo vocalGender invalido, caia no masculino. Mesma regra
    do _ficha, aplicada aqui pra valer pros dois caminhos."""
    v = str(pedido.get("voz") or "").lower()
    if "dueto" in v:
        if "male and female duet vocals" not in str(pedido.get("estilo") or "").lower():
            pedido["estilo"] = str(pedido.get("estilo") or "pop") + \
                ", dueto masculino e feminino, male and female duet vocals"
        pedido["voz"] = "m"
    elif "femin" in v:
        pedido["voz"] = "f"
    elif v.strip() in ("f", "m"):
        pedido["voz"] = v.strip()
    else:
        pedido["voz"] = "m"
    return pedido

_MARCADORES_AVISO = ("vou te mandar a letra", "me diz se", "ficou do seu gosto",
                     "altero mais alguma coisa", "vou corrigir", "letra corrigida",
                     "vou te mandar")

_RE_SECAO = re.compile(
    r"^[\[\*_~`]*\s*(Intro|Verso 1|Verso 2|Verso 3|Verso|Pré-Refrão|Pre-Refrão|"
    r"Pré-refrão|Refrão Final|Refrão|Ponte|Final|Coro)\b", re.IGNORECASE)

def _tem_aviso(linha):
    l = str(linha or "").lower()
    return any(m in l for m in _MARCADORES_AVISO)

def _limpar_letra(letra):
    """v21: remove o aviso da atendente colado no inicio da letra.
    As vezes o aviso ('Vou te mandar a letra corrigida...') sai no mesmo
    balao da letra e o Kie acabava cantando o aviso. Conservador: sem
    certeza, devolve a letra intacta."""
    texto = str(letra or "")
    linhas = texto.split("\n")
    idx = None
    for i, ln in enumerate(linhas):
        if _RE_SECAO.match(ln.strip()):
            idx = i
            break
    if idx is not None:
        # titulo = ultima linha nao vazia antes da 1a secao, se for curta
        # e nao for aviso; senao comeca na propria secao.
        j = idx - 1
        while j >= 0 and not linhas[j].strip():
            j -= 1
        inicio = idx
        if j >= 0:
            cand = linhas[j].strip()
            if len(cand) <= 70 and not _tem_aviso(cand):
                inicio = j
        return "\n".join(linhas[inicio:]).strip()
    # sem secao: tira ate 3 linhas iniciais que sejam aviso
    corte = 0
    for ln in linhas[:3]:
        if _tem_aviso(ln):
            corte += 1
        else:
            break
    if corte:
        return "\n".join(linhas[corte:]).strip()
    return texto

def _estilos_lista(estilo):
    """Quebra o ESTILO da ficha em estilos individuais:
    'gospel, romântico, sertanejo e pop' -> ['gospel', 'romântico',
    'sertanejo', 'pop']. Sem virgula nem ' e ', volta a lista com 1 item."""
    partes = []
    for pedaco in str(estilo or "").split(","):
        for sub in re.split(r"\s+e\s+", pedaco):
            sub = sub.strip().strip(".").strip()
            if sub:
                partes.append(sub)
    vistos, saida = set(), []
    for p in partes:
        chave = _norm_txt(p)
        if chave not in vistos:
            vistos.add(chave); saida.append(p)
    return saida


def _eh_opcao5(pedido):
    """Opcao 5 = pacote de QUATRO versoes (mesmo sinal que a entrega usa)."""
    pacote = _norm_txt(pedido.get("pacote") or "")
    return "QUATRO" in pacote or "OPCAO 5" in pacote


def _eh_opcao4(pedido):
    """Opcao 4 = pacote de DUAS versoes (dois estilos da ficha)."""
    pacote = _norm_txt(pedido.get("pacote") or "")
    return "DUAS" in pacote or "OPCAO 4" in pacote


def _kie_gerar_esperar(pedido, estilo, pid):
    """Uma geracao no Kie com um estilo so. Retorna (task, tracks)."""
    resp = generate(pedido.get("titulo", "Música Personalizada"), estilo,
                    pedido["letra"], pedido["voz"])
    print("kie generate", pid, "estilo:", estilo, json.dumps(resp)[:300], flush=True)
    task = (resp.get("data") or {}).get("taskId")
    if not task:
        raise RuntimeError(f"Kie recusou: {resp.get('msg') or resp}")
    tracks = []
    for _ in range(60):
        s = status(task); data = s.get("data") or {}
        if data.get("state") == "success":
            tracks = (data.get("response") or {}).get("data") or []
            break
        if data.get("state") in ("fail", "failed"):
            raise RuntimeError(f"Kie falhou: {data.get('failMsg')}")
        time.sleep(5)
    else:
        raise TimeoutError("Kie não concluiu em 5 min")
    if not tracks:
        raise RuntimeError("Kie concluiu sem faixas")
    return task, tracks


def _gerar_completas(pedido, pasta, pid):
    """Gera a musica no Kie e salva completa.mp3 (+completa2.mp3).
    Retorna (task, tracks). Levanta excecao se o Kie recusar/falhar.
    v23 (caso Vera, 22/12): OPCAO 5 gera QUATRO versoes de verdade —
    uma geracao por estilo da ficha (versao1..4.mp3, faixa 1 de cada
    geracao; a faixa 2 fica guardada como versaoNb.mp3 reserva). Com
    menos de 4 estilos distintos, repetem-se geracoes no mesmo estilo
    ate fechar as 4 versoes. A versao 1 tambem e salva como
    completa/completa2 (compat: previa, rotas e a vigia)."""
    # v21: ponto unico de saneamento antes de gerar (voz + letra limpa)
    _normalizar_voz(pedido)
    letra_antes = str(pedido.get("letra") or "")
    letra_limpa = _limpar_letra(letra_antes)
    if letra_limpa != letra_antes:
        print("v21 letra limpa", pid, "chars", len(letra_antes), "->",
              len(letra_limpa), flush=True)
        pedido["letra"] = letra_limpa
    if _eh_opcao5(pedido):
        estilos = _estilos_lista(pedido.get("estilo")) or [pedido["estilo"]]
        pedido["estilos_lista"] = [estilos[min(k, len(estilos) - 1)] for k in range(4)]
        task1, tracks1 = None, None
        for k in range(4):
            task, tracks = _kie_gerar_esperar(pedido, pedido["estilos_lista"][k], pid)
            baixar(tracks[0].get("audio_url") or tracks[0].get("audioUrl"),
                   os.path.join(pasta, f"versao{k + 1}.mp3"))
            if len(tracks) > 1:
                baixar(tracks[1].get("audio_url") or tracks[1].get("audioUrl"),
                       os.path.join(pasta, f"versao{k + 1}b.mp3"))
            if k == 0:
                task1, tracks1 = task, tracks
                baixar(tracks[0].get("audio_url") or tracks[0].get("audioUrl"),
                       os.path.join(pasta, "completa.mp3"))
                if len(tracks) > 1:
                    baixar(tracks[1].get("audio_url") or tracks[1].get("audioUrl"),
                           os.path.join(pasta, "completa2.mp3"))
        print("v23 opcao5", pid, "4 versoes geradas:", pedido["estilos_lista"], flush=True)
        return task1, tracks1
    if _eh_opcao4(pedido):
        # v32 (caso Raimundo, 23/12): OPCAO 4 sao DOIS estilos de verdade
        # (a ficha pergunta "quais sao os dois ritmos"), mas o codigo caia
        # na geracao unica com o estilo misturado ("Romantico e samba") e
        # o Kie devolvia 2 takes do mesmo genero — o cliente recebeu duas
        # versoes de samba e o romantico nunca existiu. Agora gera UMA
        # vez por estilo: completa = estilo 1, completa2 = estilo 2.
        estilos4 = _estilos_lista(pedido.get("estilo"))
        if len(estilos4) >= 2:
            pedido["estilos_lista"] = estilos4[:2]
            task1, tracks1 = None, None
            for k in range(2):
                task, tracks = _kie_gerar_esperar(pedido, estilos4[k], pid)
                baixar(tracks[0].get("audio_url") or tracks[0].get("audioUrl"),
                       os.path.join(pasta, f"versao{k + 1}.mp3"))
                if len(tracks) > 1:
                    baixar(tracks[1].get("audio_url") or tracks[1].get("audioUrl"),
                           os.path.join(pasta, f"versao{k + 1}b.mp3"))
                destino = "completa.mp3" if k == 0 else "completa2.mp3"
                baixar(tracks[0].get("audio_url") or tracks[0].get("audioUrl"),
                       os.path.join(pasta, destino))
                if k == 0:
                    task1, tracks1 = task, tracks
            print("v32 opcao4", pid, "2 versoes geradas:", estilos4[:2], flush=True)
            return task1, tracks1
    task, tracks = _kie_gerar_esperar(pedido, pedido["estilo"], pid)
    baixar(tracks[0].get("audio_url") or tracks[0].get("audioUrl"),
           os.path.join(pasta, "completa.mp3"))
    if len(tracks) > 1:
        baixar(tracks[1].get("audio_url") or tracks[1].get("audioUrl"),
               os.path.join(pasta, "completa2.mp3"))
    return task, tracks

def processar(pedido, pid=None):
    pedido = _ficha(pedido)
    pid = pid or uuid.uuid4().hex[:12]
    pasta = os.path.join(PEDIDOS, pid); os.makedirs(pasta, exist_ok=True)
    with open(os.path.join(pasta, "pedido.json"), "w") as f:
        json.dump({**pedido, "id": pid, "estado": "gerando"}, f, ensure_ascii=False)
    task, tracks = _gerar_completas(pedido, pasta, pid)
    completa = os.path.join(pasta, "completa.mp3")
    previa = os.path.join(pasta, "previa.mp3")
    cortar_previa(completa, previa)
    estado = {"id": pid, "estado": "previa_pronta", "task": task,
              "duracao": tracks[0].get("duration"), "previa": previa, "completa": completa}
    with open(os.path.join(pasta, "pedido.json"), "w") as f:
        json.dump({**pedido, **estado}, f, ensure_ascii=False)
    base = pedido.get("base_url") or "https://ponte-musica-ws.onrender.com"
    if ENVIA_PREVIA:
        try:
            entregar_previa(pedido, pid, f"{base}/previa/{pid}.mp3")
        except Exception as e:
            print("erro entrega", pid, e, flush=True)
    else:
        print("sem previa (ENVIA_PREVIA=False): completa sai apos o Pix", pid, flush=True)
    # Registra o pedido como aguardando comprovante: a vigia (vigia_comprovantes)
    # passa a ler a conversa e, se o Pix conferir (favorecido + valor),
    # entrega a completa que ja ficou gerada e guardada.
    try:
        arq = os.path.join(pasta, "pedido.json")
        d = json.load(open(arq))
        if d.get("telefone") and d.get("valor"):
            d.update({"estado": "aguardando_comprovante",
                      "valor": d.get("valor"),
                      "chave_pix": d.get("chave_pix"),
                      "favorecido": d.get("favorecido"),
                      "telefone": d.get("telefone"),
                      "conexao": d.get("conexao"),
                      "pacote": d.get("pacote"),
                      "base_url": base,
                      "msgs_base": d.get("_total_msgs") or 0,
                      "previa_em": time.time(),
                      "comprovantes_vistos": []})
            json.dump(d, open(arq, "w"), ensure_ascii=False)
            print("aguardando comprovante", pid, "valor", d.get("valor"), flush=True)
    except Exception as e:
        print("erro ao registrar aguardando", pid, e, flush=True)
    return estado

# ---------- vigia de comprovantes: prévia entregue -> Pix conferido -> completa ----------
# v32 (23/12): SEM PREVIA nesta operacao (decisao dele de 22/12). A v31
# ainda disparava a previa de 30s pela rota /pedido (caso Sergio, 23/12:
# o resgate manual mandou previa pra cliente que ja tinha pago). Com a
# trava, a ponte nao dispara previa nem pelo /pedido nem pela intencao
# da ficha: ficha -> comprovante conferido -> musica completa.
ENVIA_PREVIA = False

FAVORECIDO_PADRAO = "WHESLLEY SANTOS"

def _norm_txt(s):
    s = unicodedata.normalize("NFD", str(s or ""))
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", s.upper()).strip()

def _valor_num(v):
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v or "").strip().replace("R$", "").strip()
    if not s:
        return None
    s = re.sub(r"[^0-9\.,]", "", s)
    try:
        if "," in s and "." in s:
            s = s.replace(".", "").replace(",", ".")
        elif "," in s:
            s = s.replace(",", ".")
        return float(s)
    except Exception:
        return None

def _conversa_do_telefone(tel, conexao="", desde=0):
    esc = _achar_contato(tel, conexao)
    if not esc:
        return None, []
    cid = esc.get("contact_id")
    if not cid:
        return None, []
    return cid, _ler_msgs(cid, desde)

def _url_midia(obj):
    """Acha a URL da mídia dentro de uma mensagem (formato varia)."""
    achados = []
    def anda(o):
        if isinstance(o, dict):
            for v in o.values():
                anda(v)
        elif isinstance(o, list):
            for v in o:
                anda(v)
        elif isinstance(o, str) and o.startswith("http"):
            achados.append(o)
    anda(obj)
    for u in achados:
        lu = u.lower()
        if any(x in lu for x in (".jpg", ".jpeg", ".png", ".webp", ".pdf",
                                 "media", "storage", "supabase", "whatsapp")):
            return u
    return achados[0] if achados else None

def _midia_candidata(msg):
    """Mensagem do CLIENTE com mídia (foto do comprovante). Retorna
    ("url", link) se o link já vier na mensagem, ("mid", message_id) se
    precisar buscar o link via zapdata_message_media, ou None.
    (Em 21/12 a vigia não achava foto nenhuma: a conversa NÃO traz o link
    da mídia — o link vem da ferramenta zapdata_message_media.)"""
    if not isinstance(msg, dict):
        return None
    if str(msg.get("de") or "") in ("atendente", "automacao"):
        return None
    tipo = str(msg.get("tipo") or "").lower()
    if tipo in ("audio", "voice", "ptt", "video"):
        return None
    url = _url_midia(msg)
    if url:
        if url.lower().split("?")[0].endswith((".mp3", ".ogg", ".opus", ".m4a", ".wav", ".mp4")):
            return None
        return ("url", url)
    if tipo in ("text", "texto", ""):
        return None
    mid = msg.get("message_id") or msg.get("id")
    if mid:
        return ("mid", str(mid))
    return None


def _marcas_midia(msg, ref=None):
    """Todas as marcas de uma midia (ref, message_id e url): o mesmo
    comprovante pode aparecer com ref diferente em leituras diferentes
    (url assinada muda, message_id nao). v31: marca por todas as vias
    pra coleta do video nunca reencontrar um comprovante ja conferido."""
    marcas = set()
    valores = [ref]
    if isinstance(msg, dict):
        valores += [msg.get("message_id"), msg.get("id"), _url_midia(msg)]
    for v in valores:
        if v:
            marcas.add(hashlib.sha256(str(v).encode()).hexdigest()[:16])
    return marcas

def _link_da_midia(message_id):
    resp = mcp("tools/call", {"name": "zapdata_message_media",
                              "arguments": {"message_id": message_id}})
    dados = _mcp_json(resp)
    url = _url_midia(dados) or _url_midia(resp)
    print("vigia: message_media", message_id, json.dumps(dados)[:300], flush=True)
    return url

def _baixar_midia(url):
    tentativas = [{},
                  {"Authorization": "Bearer " + os.environ.get("ZAPDATA_MCP_TOKEN", "")},
                  {"Authorization": "Bearer " + os.environ.get("ZAPDATA_API_KEY", "")}]
    ultimo = None
    for headers in tentativas:
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except Exception as e:
            ultimo = e
    raise RuntimeError(f"nao baixou a midia: {ultimo}")

def ler_comprovante(arq_bytes, reforco=False):
    """Lê o comprovante (foto OU PDF) com IA de visão. Retorna dict ou None.
    PDF entra como arquivo (decisão dele, 21/12): muito cliente manda o
    comprovante em PDF e não sabe tirar print — a leitura é da ponte.
    reforco=True é a 2ª leitura (v22): prompt exige o nome do favorecido
    letra por letra, sem aproximar nomes parecidos (Viana != Vieira)."""
    chave = os.environ.get("OPENAI_API_KEY", "").strip()
    if not chave:
        return None
    import base64
    prompt_txt = (
        "Você está lendo um comprovante de Pix brasileiro. Extraia: "
        "favorecido (nome de quem RECEBEU o dinheiro), valor (número, ex.: 9.99), "
        "data do pagamento (formato DD/MM/AAAA) e hora do pagamento (formato HH:MM). "
        "Se não for um comprovante de Pix "
        "ou estiver ilegível, marque legivel como false. Responda SOMENTE com um "
        "JSON assim: {\"favorecido\": \"...\", \"valor\": 0.0, \"data\": \"...\", \"hora\": \"...\", \"legivel\": true}")
    if reforco:
        prompt_txt += (
            " ATENÇÃO MÁXIMA ao nome do favorecido: leia LETRA POR LETRA, "
            "exatamente como está impresso, sem completar nem corrigir o nome "
            "e sem trocar por um nome parecido (por exemplo: Viana é diferente "
            "de Vieira; Souza é diferente de Sousa). Se uma letra estiver "
            "ambígua, prefira a leitura mais literal do que está impresso.")
    if arq_bytes[:4] == b"%PDF":
        parte = {"type": "file", "file": {
            "filename": "comprovante.pdf",
            "file_data": "data:application/pdf;base64,"
                         + base64.b64encode(arq_bytes).decode()}}
    else:
        if arq_bytes[:3] == b"\xff\xd8\xff":
            mime = "image/jpeg"
        elif arq_bytes[:8] == b"\x89PNG\r\n\x1a\n":
            mime = "image/png"
        elif arq_bytes[:4] == b"RIFF":
            mime = "image/webp"
        else:
            mime = "image/jpeg"
        parte = {"type": "image_url", "image_url": {
            "url": f"data:{mime};base64," + base64.b64encode(arq_bytes).decode()}}
    if reforco:
        prompt_txt += (
            " Na DATA, leia digito por digito: muitos bancos mostram a data "
            "como AAAA-MM-DD ou AAAA/MM/DD (ano-mes-dia) e outros como "
            "DD/MM/AAAA. Identifique o ANO real impresso (ex.: 2026, nao "
            "troque por outro ano) e responda sempre em DD/MM/AAAA.")
    modelo = (os.environ.get("OPENAI_VISION_MODEL_FORTE", "gpt-4o") if reforco
              else os.environ.get("OPENAI_VISION_MODEL", "gpt-4o-mini"))
    corpo = {"model": modelo,
             "response_format": {"type": "json_object"},
             "messages": [{"role": "user", "content": [
                 {"type": "text", "text": prompt_txt}, parte]}]}
    req = urllib.request.Request("https://api.openai.com/v1/chat/completions",
        data=json.dumps(corpo).encode(), method="POST",
        headers={"Authorization": f"Bearer {chave}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=90) as r:
        resp = json.loads(r.read())
    texto = resp["choices"][0]["message"]["content"].replace("```json", "").replace("```", "").strip()
    return json.loads(texto)

_MESES = {"jan": 1, "fev": 2, "mar": 3, "abr": 4, "mai": 5, "jun": 6,
          "jul": 7, "ago": 8, "set": 9, "out": 10, "nov": 11, "dez": 12,
          "janeiro": 1, "fevereiro": 2, "marco": 3, "abril": 4, "maio": 5,
          "junho": 6, "julho": 7, "agosto": 8, "setembro": 9, "outubro": 10,
          "novembro": 11, "dezembro": 12}

def _data_lida(leitura):
    """Data do pagamento lida do comprovante -> datetime.date ou None."""
    from datetime import date
    bruto = _norm_txt(leitura.get("data")).lower()
    if not bruto:
        return None
    try:
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})", bruto)
        if m:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        m = re.search(r"(\d{1,2})[/\- ](\d{1,2})[/\- ](\d{4})", bruto)
        if m:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        m = re.search(r"(\d{1,2})\s*(?:de\s*)?([a-z]{3,})\s*(?:de\s*)?(\d{4})", bruto)
        if m and (m.group(2) in _MESES or m.group(2)[:3] in _MESES):
            return date(int(m.group(3)), _MESES.get(m.group(2), _MESES[m.group(2)[:3]]),
                        int(m.group(1)))
    except Exception:
        return None
    return None

def _hora_lida(leitura):
    """Hora do pagamento (h, m) do campo hora ou embutida na data, ou None."""
    bruto = str(leitura.get("hora") or "") + " " + str(leitura.get("data") or "")
    m = re.search(r"(\d{1,2}):(\d{2})", bruto)
    if m:
        return (int(m.group(1)), int(m.group(2)))
    return None

_FAV_CANONICO = "WHESLLEY SANTOS PEREIRA"
_PREPOS = ("de", "da", "do", "das", "dos", "e")

def _fav_tokens(s):
    t = _norm_txt(s).lower()
    t = re.sub(r"[^a-z ]", " ", t)
    return [p for p in t.split() if p not in _PREPOS]

def _dist_max1(a, b):
    """True se a e b diferem por no maximo 1 edicao (troca, falta ou
    sobra de 1 letra)."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        return sum(1 for x, y in zip(a, b) if x != y) == 1
    if la > lb:
        a, b, la, lb = b, a, lb, la
    i = j = dif = 0
    while i < la and j < lb:
        if a[i] == b[j]:
            i += 1; j += 1
        else:
            j += 1; dif += 1
            if dif > 1:
                return False
    return True


def _dist_max2(a, b):
    """True se a e b diferem por no maximo 2 edicoes (troca, falta ou
    sobra de letra), por distancia de edicao classica."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 2:
        return False
    ant = list(range(lb + 1))
    for i in range(1, la + 1):
        atual = [i] + [0] * lb
        for j in range(1, lb + 1):
            custo = 0 if a[i - 1] == b[j - 1] else 1
            atual[j] = min(ant[j] + 1, atual[j - 1] + 1, ant[j - 1] + custo)
        ant = atual
    return ant[lb] <= 2


def _nome_abrev(lido, canon):
    """Nome lido no comprovante bate com o canonico aceitando abreviacao
    bancaria: nome do meio virando inicial ou sumindo. Ultimo sobrenome
    EXATO; nenhum token estranho. v24: o PRIMEIRO nome tolera 1 letra de
    diferenca (a visao leu JORGES por JORGE num PDF e reprovou cliente
    que pagou certo) — com nome do meio e sobrenome exatos, 1 letra no
    primeiro nome nao abre brecha pra outro favorecido.
    v32 (23/12): mesma tolerancia ampliada da wsanto-5 — na ponte do W
    Santo o banco grafou "Whasley" por "Wheslley" e barrou Pix bom.
    Primeiro nome com 5+ letras, mesma inicial e ate 2 edicoes tambem
    passa (grafia de banco do MESMO nome); meio e ultimo sobrenome
    seguem exatos, outra pessoa continua barrada."""
    if len(lido) < 2 or len(canon) < 2:
        return False
    primeiro_ok = (lido[0] == canon[0]
                   or (len(lido[0]) >= 4 and len(canon[0]) >= 4
                       and _dist_max1(lido[0], canon[0]))
                   or (len(lido[0]) >= 5 and len(canon[0]) >= 5
                       and lido[0][0] == canon[0][0]
                       and _dist_max2(lido[0], canon[0])))
    if not primeiro_ok or lido[-1] != canon[-1]:
        return False
    meios = canon[1:-1]
    j = 0
    for tok in lido[1:-1]:
        achou = False
        while j < len(meios):
            c = meios[j]
            j += 1
            if tok == c or (len(tok) == 1 and c.startswith(tok)):
                achou = True
                break
        if not achou:
            return False
    return True

def _fav_bate(lido, esperado):
    """Favorecido confere: regra antiga (substring) OU abreviacao bancaria
    contra o nome esperado e contra o nome completo canonico."""
    lt = _fav_tokens(lido)
    for cand in (_fav_tokens(esperado), _fav_tokens(_FAV_CANONICO)):
        if _nome_abrev(lt, cand):
            return True
    return False

def _conferiu_com_releitura(d, img):
    """v22/v24: confere o comprovante; se reprovar (nome, valor OU data),
    rele a imagem UMA vez com prompt reforçado e o modelo de visão FORTE
    antes de qualquer aviso ao cliente. A visão mini já trocou Viana por
    Vieira, JORGE por JÓRGES e a data 22/12/2026 por 29/12/2022 — cliente
    que pagou certo foi reprovado e um desistiu. A aceitação continua
    estrita: a releitura só dá à LEITURA uma 2ª chance; comprovante de
    outra pessoa ou de outro dia reprova nas duas. Retorna (ok, motivo,
    codigo, leitura_final)."""
    leitura = ler_comprovante(img)
    if leitura is None:
        raise ValueError("leitura vazia")
    ok, motivo, codigo = _conferiu(d, leitura)
    if ok:
        return ok, motivo, codigo, leitura
    try:
        leitura2 = ler_comprovante(img, reforco=True)
    except Exception:
        leitura2 = None
    if not leitura2:
        return ok, motivo, codigo, leitura
    ok2, motivo2, codigo2 = _conferiu(d, leitura2)
    print("vigia: releitura reforcada ->", ok2, "|", motivo2, flush=True)
    return ok2, motivo2, codigo2, leitura2


def _conferiu(d, leitura):
    if not leitura or not leitura.get("legivel"):
        return False, "comprovante ilegivel ou nao e Pix", "ilegivel"
    fav_esperado = str(d.get("favorecido") or FAVORECIDO_PADRAO)
    ok_fav = _fav_bate(leitura.get("favorecido"), fav_esperado)
    if not ok_fav:
        return False, f"favorecido lido '{leitura.get('favorecido')}' != esperado '{fav_esperado}'", "favorecido"
    valor_esperado = _valor_num(d.get("valor"))
    valor_lido = _valor_num(leitura.get("valor"))
    if valor_lido is None or valor_esperado is None:
        return False, "valor nao lido", "valor"
    if valor_lido < valor_esperado - 0.01:
        return False, f"valor lido {valor_lido} < esperado {valor_esperado}", "valor"
    # Data (regra dele, 21/12): o Pix tem que ser do dia do pedido em
    # diante — comprovante antigo reaproveitado nao passa. Se for do
    # mesmo dia, a hora nao pode ser bem anterior a previa (folga 10 min).
    from datetime import datetime
    from zoneinfo import ZoneInfo
    dl = _data_lida(leitura)
    ref = datetime.fromtimestamp(float(d.get("previa_em") or time.time()),
                                 ZoneInfo("America/Sao_Paulo"))
    if dl is None:
        return False, "data do comprovante nao identificada", "data"
    if dl < ref.date():
        return False, f"data lida {dl} anterior ao pedido {ref.date()}", "data"
    if dl == ref.date():
        hl = _hora_lida(leitura)
        if hl and (hl[0] * 60 + hl[1]) < (ref.hour * 60 + ref.minute - 10):
            return False, f"hora lida {hl} anterior ao pedido {ref}", "data"
    return True, "favorecido, valor e data conferem", "ok"

_ULTIMA_LEITURA = {}


REAJUSTE_VALOR = 5.99

def _parse_reajuste(texto):
    """Especificacao do reajuste na linha 'REAJUSTE: ...' que a atendente
    escreve no atendimento (contrato do prompt): pares chave=valor
    separados por ';'. Chaves: nome, troca (Antigo>Novo), estilo, voz.
    Retorna dict ou None."""
    m = re.search(r"REAJUSTE\s*:\s*(.+)", str(texto or ""), re.I)
    if not m:
        return None
    spec = {}
    for parte in m.group(1).split(";"):
        if "=" not in parte:
            continue
        k, v = parte.split("=", 1)
        k = _norm_txt(k).strip().lower()
        v = v.strip().strip("*").strip()
        if k in ("nome", "estilo", "voz") and v:
            spec[k] = v
        elif k == "troca" and ">" in v:
            a, b = v.split(">", 1)
            if a.strip() and b.strip():
                spec["troca"] = (a.strip(), b.strip())
    return spec or None


def _trocar_nome(letra, antigo, novo):
    """Troca as ocorrencias do nome (palavra inteira), respeitando a
    caixa da ocorrencia: Bene->Bené, bene->Bené, BENE->BENÉ."""
    variantes = []
    for forma in (antigo, antigo.capitalize(), antigo.upper(), antigo.lower()):
        if forma not in variantes:
            variantes.append(forma)

    def alvo(forma):
        if forma.isupper():
            return novo.upper()
        return novo

    for forma in sorted(variantes, key=len, reverse=True):
        letra = re.sub(r"(?<!\w)" + re.escape(forma) + r"(?!\w)",
                       lambda mm: alvo(mm.group(0)), letra)
    return letra


def _aplicar_reajuste(letra, spec):
    """Aplica nome/troca na letra. Retorna a letra (ajustada ou igual,
    quando o ajuste e so de estilo/voz) ou None se a spec esta vazia."""
    if not spec:
        return None
    nova = str(letra or "")
    if spec.get("troca"):
        a, b = spec["troca"]
        nova = _trocar_nome(nova, a, b)
    nome = spec.get("nome")
    if nome:
        alvo_norm = _norm_txt(nome)
        achado = None
        for t in re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ]+", nova):
            if _norm_txt(t) == alvo_norm:
                achado = t
                break
        if achado is not None:
            if achado != nome:
                nova = _trocar_nome(nova, achado, nome)
        else:
            linhas = nova.split("\n")

            def _inserir(idx):
                base = linhas[idx].strip()
                if not base or base.startswith("["):
                    return False
                if _norm_txt(base).startswith(alvo_norm):
                    return True
                if base[:1].isupper() and len(base) > 1 and base[1].islower():
                    base = base[:1].lower() + base[1:]
                linhas[idx] = nome + ", " + base
                return True

            inseriu = False
            for i, ln in enumerate(linhas):
                if re.match(r"\s*\[.*refr", ln, re.I):
                    j = i + 1
                    while j < len(linhas) and not linhas[j].strip():
                        j += 1
                    if j < len(linhas) and _inserir(j):
                        inseriu = True
            if not inseriu:
                # sem refrao: primeira linha cantada apos o 1o cabecalho
                viu_cab = False
                for i, ln in enumerate(linhas):
                    if ln.strip().startswith("["):
                        viu_cab = True
                    elif viu_cab and ln.strip():
                        _inserir(i)
                        break
            nova = "\n".join(linhas)
    return nova


def _entregar_reajuste(d, pid):
    """Entrega a versao ajustada (mesmos arquivos da geracao, refeitos)."""
    tel = "".join(c for c in str(d.get("telefone") or "") if c.isdigit())
    if len(tel) <= 11:
        tel = "55" + tel
    base = d.get("base_url") or "https://ponte-musica-ws.onrender.com"
    pasta = os.path.join(PEDIDOS, pid)
    if _eh_opcao5(d) and all(os.path.exists(os.path.join(pasta, f"versao{k}.mp3"))
                             for k in (1, 2, 3, 4)):
        for k in range(4):
            texto = ("🎉✅ SEU AJUSTE FOI ENTREGUE! Aqui estão as versões "
                     "ajustadas da sua música ❤️🎶" if k == 0
                     else f"Versão {k + 1} ajustada 🎶")
            resp = _enviar_audio(tel, d.get("conexao", "977192347"),
                                 f"{base}/versao{k + 1}/{pid}.mp3", texto)
            print("entrega reajuste opcao5", pid, k + 1, json.dumps(resp)[:250], flush=True)
            if k < 3:
                time.sleep(50)
        return True
    resp = _enviar_audio(tel, d.get("conexao", "977192347"),
                         f"{base}/completa/{pid}.mp3",
                         "🎉✅ SEU AJUSTE FOI ENTREGUE! Aqui está sua música "
                         "ajustada ❤️🎶 Obrigado pela confiança!")
    print("entrega reajuste mcp", pid, tel, json.dumps(resp)[:300], flush=True)
    if os.path.exists(os.path.join(pasta, "completa2.mp3")):
        resp2 = _enviar_audio(tel, d.get("conexao", "977192347"),
                              f"{base}/completa2/{pid}.mp3",
                              "E aqui a versão 2 ajustada 🎶")
        print("entrega reajuste completa2", pid, json.dumps(resp2)[:250], flush=True)
    return True


def _vigiar_reajuste(pid, pasta, d):
    """v25 (casos Fabiola e Alessandra, 22/12): reajuste PAGO tambem
    produz sozinho. A atendente anota a linha REAJUSTE: ... no
    atendimento; quando chega um comprovante de R$ 5,99 que confere, a
    ponte aplica o ajuste na letra, gera de novo e entrega. Sem isso, o
    cliente pagava o reajuste e nada acontecia — a atendente repetia
    'em producao' por horas. Sem a linha REAJUSTE:, nao inventa: o caso
    segue manual, como hoje."""
    arq = os.path.join(pasta, "pedido.json")
    if time.time() - float(d.get("entregue_em") or 0) > 7 * 24 * 3600:
        return
    agora = time.time()
    if agora - _ULTIMA_LEITURA.get(pid + ":rej", 0) < 240:
        return
    _ULTIMA_LEITURA[pid + ":rej"] = agora
    tel = "".join(c for c in str(d.get("telefone") or "") if c.isdigit())
    base = int(d.get("msgs_base") or 0)
    inicio = max(0, base - 5)
    if d.get("_contact_id"):
        msgs = _conversa_por_contato(d["_contact_id"], inicio)
    else:
        _cid, msgs = _conversa_do_telefone(tel, str(d.get("conexao") or ""), inicio)
    if not msgs:
        return
    novas = msgs[max(0, base - inicio):]
    spec, idx_spec = None, -1
    for i, mm in enumerate(novas):
        if str(mm.get("de") or "") == "cliente":
            continue
        s = _parse_reajuste(mm.get("texto"))
        if s:
            spec, idx_spec = s, i
    if not spec:
        return
    feitos = set(d.get("reajustes_marcas") or [])
    vistos = set(d.get("comprovantes_vistos") or [])
    for i, mm in enumerate(novas):
        if i <= idx_spec:
            continue
        cand = _midia_candidata(mm)
        if not cand:
            continue
        fonte, ref = cand
        marca = hashlib.sha256(ref.encode()).hexdigest()[:16]
        if marca in feitos or marca in vistos:
            continue
        if not os.environ.get("OPENAI_API_KEY", "").strip():
            return
        feitos.add(marca)
        d["reajustes_marcas"] = sorted(feitos)
        json.dump(d, open(arq, "w"), ensure_ascii=False)
        try:
            url = ref if fonte == "url" else _link_da_midia(ref)
            if not url:
                continue
            img = _baixar_midia(url)
            dchk = {"favorecido": d.get("favorecido") or FAVORECIDO_PADRAO,
                    "valor": REAJUSTE_VALOR,
                    "previa_em": d.get("entregue_em") or d.get("previa_em")}
            ok, motivo, codigo, leitura = _conferiu_com_releitura(dchk, img)
        except Exception as e:
            print("vigia reajuste:", pid, "erro lendo comprovante:", e, flush=True)
            continue
        print("vigia reajuste:", pid, "comprovante lido:",
              json.dumps(leitura, ensure_ascii=False)[:250],
              "| conferiu:", ok, "|", motivo, flush=True)
        if not ok:
            dav = dict(d)
            dav["valor"] = REAJUSTE_VALOR
            _avisar_nao_conferiu(dav, leitura, codigo)
            return
        nova_letra = _aplicar_reajuste(d.get("letra") or "", spec)
        if nova_letra is None:
            print("vigia reajuste:", pid, "spec nao aplicavel:", spec, flush=True)
            return
        d["letra"] = nova_letra
        if spec.get("estilo"):
            d["estilo"] = spec["estilo"]
        if spec.get("voz"):
            d["voz"] = spec["voz"]
            _normalizar_voz(d)
        json.dump(d, open(arq, "w"), ensure_ascii=False)
        print("vigia reajuste:", pid, "gerando versao ajustada:", spec, flush=True)
        _gerar_completas(d, pasta, pid)
        _entregar_reajuste(d, pid)
        d = json.load(open(arq))
        d["ultimo_reajuste_em"] = time.time()
        json.dump(d, open(arq, "w"), ensure_ascii=False)
        print("vigia reajuste:", pid, "REAJUSTE ENTREGUE", flush=True)
        return



# ---------- VIDEO COM FOTOS (v27, pedido dele 22/12) ----------
# Ele aprovou: a ponte monta o video sozinha, custo ZERO de credito
# (ffmpeg local, sem OpenAI e sem Kie). Le a ficha: o pacote de video
# PAGO no Pix define as fotos (R$ 10,00 = 5 / R$ 14,99 = 10 /
# R$ 24,99 = 15). Cliente mandou foto a mais? Entram so as do pacote,
# na ordem em que ele mandou. Mandou de menos? Avisa uma vez que o
# video sai ainda hoje e espera as fotos chegarem.
VIDEO_TIERS = {10.00: 5, 14.99: 10, 24.99: 15}
MUSICA_PRECOS = {1: 9.99, 2: 4.99, 3: 14.99, 4: 14.99, 5: 24.99}

def _video_fotos_de(pacote_txt, ficha_txt, total):
    """Fotos do video deste pedido (0 = sem video).
    1) Linha explicita na ficha: 'VIDEO: 10 fotos'.
    2) Sem a linha: Total - preco da opcao de musica = faixa do video.
    A conferencia e pelo valor da ficha/Pix, nao pela fala do cliente."""
    texto = (ficha_txt or "") + "\n" + (pacote_txt or "")
    m = re.search(r"V[I\u00cd]DEO[^0-9]{0,30}?(\d{1,2})\s*FOTOS", texto, re.I)
    if m and int(m.group(1)) in (5, 10, 15):
        return int(m.group(1))
    if total:
        mo = re.search(r"OP[C\u00c7][A\u00c3]O\s*(\d)", pacote_txt or "", re.I)
        if mo and int(mo.group(1)) in MUSICA_PRECOS:
            resto = round(float(total) - MUSICA_PRECOS[int(mo.group(1))], 2)
            for valor, n in VIDEO_TIERS.items():
                if abs(resto - valor) < 0.03:
                    return n
    return 0

def _video_fotos_pedido(d):
    n = int(d.get("video_fotos") or 0)
    if n:
        return n
    return _video_fotos_de(d.get("pacote") or "", "", d.get("valor"))

def _enviar_texto(tel, conexao, texto):
    iid, _fid = descobrir_ids(conexao or "977192347")
    return mcp("tools/call", {"name": "zapdata_send_message", "arguments": {
        "phone": tel, "channel_id": iid, "type": "text", "text": texto}})

def _fotos_da_conversa(d, msgs, limite=0):
    """Midias do CLIENTE candidatas a foto do video, na ordem da
    conversa. v31 (caso Luzia 22/12, comprovante entrou no video):
    tres cercas, nenhuma depende de contagem manual —
    1) documento/PDF nunca e foto (o comprovante em PDF vinha como
       message_id, sem '.pdf' na ref, e escapava da cerca antiga);
    2) qualquer midia ja conferida como comprovante sai por TODAS as
       marcas (ref, message_id, url), nao so pela ref;
    3) sobrou midia alem do pacote? As primeiras saem (maximo 2): o
       comprovante e mandado ANTES das fotos, entao o excesso mora no
       comeco da fila. Cliente mandou foto a mais: entram as do pacote.
    'fotos_pular' continua existindo so como ajuste manual de resgate."""
    vistos = set(d.get("comprovantes_vistos") or [])
    itens = []
    for mm in msgs:
        if str(mm.get("de") or "") != "cliente":
            continue
        tipo = str(mm.get("tipo") or "").lower()
        if tipo in ("audio", "voice", "ptt", "text", "texto", "",
                    "sticker", "reaction", "figurinha",
                    "document", "documento", "file", "arquivo", "pdf"):
            continue
        if _marcas_midia(mm) & vistos:
            continue  # comprovante ja conferido nao e foto do video
        if tipo == "video":
            url = _url_midia(mm)
            mid = mm.get("message_id") or mm.get("id")
            if url:
                itens.append(("video", url))
            elif mid:
                itens.append(("video", str(mid)))
            continue
        cand = _midia_candidata(mm)
        if not cand:
            continue
        fonte, ref = cand
        if _marcas_midia(mm, ref) & vistos:
            continue
        if str(ref).lower().split("?")[0].endswith(".pdf"):
            continue
        itens.append(("foto", ref))
    pular = int(d.get("fotos_pular") or 0)
    if pular:
        itens = itens[pular:]
    if limite and len(itens) > limite:
        excesso = min(len(itens) - limite, 2)
        print("vigia video: excesso inicial fora (comprovante mora no",
              "comeco):", excesso, "de", len(itens), "pacote", limite,
              flush=True)
        itens = itens[excesso:]
    return itens

def _baixar_fotos(pasta, itens, limite, hashes_comprovante=()):
    """Baixa e normaliza as fotos (jpg) na pasta do pedido. So as do
    pacote: passou do limite, o resto nem baixa. Video do cliente
    entra como 1 frame (a foto dele). Retorna os caminhos salvos.
    v33: cada foto e salva com a MARCA da midia no nome
    (foto_<marca>.jpg) e a retomada e por identidade, nao por indice:
    na versao por indice, uma foto que falhava no meio da fila fazia as
    seguintes deslocarem — a que falhou nunca mais era tentada e outra
    entrava duplicada no lugar dela, e a contagem podia travar pra
    sempre sem ninguem saber."""
    pasta_fotos = os.path.join(pasta, "fotos")
    os.makedirs(pasta_fotos, exist_ok=True)
    salvas = []
    for kind, ref in itens:
        if len(salvas) >= limite:
            break
        marca = hashlib.sha256(str(ref).encode()).hexdigest()[:12]
        destino = os.path.join(pasta_fotos, f"foto_{marca}.jpg")
        if os.path.exists(destino) and os.path.getsize(destino) > 5000:
            salvas.append(destino)
            continue  # ja baixada num ciclo anterior (pela marca)
        try:
            url = ref if str(ref).startswith("http") else _link_da_midia(ref)
            if not url:
                continue
            if url.lower().split("?")[0].endswith(".pdf"):
                continue
            bruto = _baixar_midia(url)
            if bruto[:4] == b"%PDF":
                continue
            if hashlib.sha256(bruto).hexdigest() in set(hashes_comprovante or ()):
                print("vigia video: arquivo igual ao comprovante, fora",
                      flush=True)
                continue
            cru = os.path.join(pasta_fotos, f"cru_{marca}")
            with open(cru, "wb") as f:
                f.write(bruto)
            if kind == "video":
                subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", "1",
                                "-i", cru, "-frames:v", "1", destino],
                               check=True, timeout=120)
            else:
                subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", cru,
                                destino], check=True, timeout=120)
            if os.path.exists(destino) and os.path.getsize(destino) > 5000:
                salvas.append(destino)
        except Exception as e:
            print("vigia video: midia nao aproveitada:", e, flush=True)
            continue
    return salvas[:limite]

def _duracao_mp3(caminho):
    try:
        return float(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", caminho], timeout=60).decode().strip())
    except Exception:
        return 180.0


def _garantir_tamanho_video(saida, audio):
    """WhatsApp recusa midia acima de 16MB (achado do Vinicius, 26/12:
    video de cliente nao chegou por passar do limite). Se o video final
    passar de 15.5MB, re-encoda com bitrate calculado pra caber."""
    limite = 15_500_000
    try:
        if os.path.getsize(saida) <= limite:
            return saida
    except Exception:
        return saida
    dur = _duracao_mp3(audio) or 180
    bv = max(int(14_800_000 * 8 / dur) - 128_000, 250_000)
    tmp = saida.replace(".mp4", "_fit.mp4")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", saida,
                    "-c:v", "libx264", "-preset", "ultrafast",
                    "-threads", "1", "-b:v", str(bv),
                    "-maxrate", str(bv), "-bufsize", str(bv * 2),
                    "-c:a", "aac", "-b:a", "128k",
                    "-movflags", "+faststart", tmp],
                   check=True, timeout=600)
    os.replace(tmp, saida)
    print("video: re-encodado pra caber em 16MB, bitrate", bv, flush=True)
    return saida

def _montar_video(pasta, fotos, audio, saida):
    """Slideshow vertical 720x1280 (padrao de WhatsApp/Status): fotos
    passando com fade, e a MUSICA ENTREGUE de fundo, na duracao dela.
    v30: render LEVE de proposito — sem zoompan e em 720p. Nas v28/v29
    a montagem derrubou a instancia do Render DUAS vezes no meio
    (instancia pequena, 512MB): o zoom em 1080p estourava a memoria e
    o restart apagava os pedidos. Foto parada com fade e o que cabe
    com folga; o WhatsApp comprime o video de qualquer jeito."""
    dur = _duracao_mp3(audio)
    n = len(fotos)
    seg = min(max(dur / n, 4.0), 10.0)
    total_segs = int(dur / seg) + 1
    seq = [fotos[i % n] for i in range(total_segs)]
    partes = []
    for i, foto in enumerate(seq):
        parte = os.path.join(pasta, f"vparte_{i:02d}.mp4")
        vf = ("scale=720:1280:force_original_aspect_ratio=increase,"
              "crop=720:1280,"
              f"fade=t=in:st=0:d=0.6,fade=t=out:st={max(seg - 0.6, 0.1)}:d=0.6,"
              "format=yuv420p")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-loop", "1",
                        "-i", foto, "-vf", vf, "-t", str(seg),
                        "-r", "30", "-c:v", "libx264", "-preset",
                        "ultrafast", "-threads", "1", "-crf", "24", parte],
                       check=True, timeout=600)
        partes.append(parte)
    lista = os.path.join(pasta, "vlista.txt")
    with open(lista, "w") as f:
        for p in partes:
            f.write(f"file '{p}'\n")
    bruto = os.path.join(pasta, "video_bruto.mp4")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat",
                    "-safe", "0", "-i", lista, "-c", "copy", bruto],
                   check=True, timeout=600)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", bruto,
                    "-i", audio, "-map", "0:v", "-map", "1:a",
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
                    "-shortest", "-movflags", "+faststart", saida],
                   check=True, timeout=600)
    return _garantir_tamanho_video(saida, audio)

def _entregar_video(d, pid):
    tel = "".join(c for c in str(d.get("telefone") or "") if c.isdigit())
    if len(tel) <= 11:
        tel = "55" + tel
    base = d.get("base_url") or "https://ponte-musica-ws.onrender.com"
    iid, _fid = descobrir_ids(d.get("conexao") or "977192347")
    resp = mcp("tools/call", {"name": "zapdata_send_message", "arguments": {
        "phone": tel, "channel_id": iid, "type": "video",
        "media_url": f"{base}/video/{pid}.mp4", "text": ""}})
    print("entrega video mcp", pid, tel, json.dumps(resp)[:400], flush=True)
    time.sleep(1)
    _enviar_texto(tel, d.get("conexao"),
                  "\U0001f389\u2705 SEU V\u00cdDEO FOI ENTREGUE! "
                  "Aqui est\u00e1 o seu v\u00eddeo com as fotos e a sua m\u00fasica "
                  "\u2764\ufe0f\U0001f3b6 Obrigado pela confian\u00e7a!")
    return True

def _alertar_video(d, motivo):
    """v33: video travado nao some em silencio — vira alerta visivel em
    GET /alertas, no mesmo registro do alerta da ficha sem letra."""
    try:
        reg = {}
        if os.path.exists(DESCOBERTA_ARQ):
            reg = json.load(open(DESCOBERTA_ARQ))
        tel = "".join(c for c in str(d.get("telefone") or "") if c.isdigit())
        _registrar_alerta(reg, tel, "video: " + motivo, "")
        with open(DESCOBERTA_ARQ, "w") as f:
            json.dump(reg, f, ensure_ascii=False)
    except Exception as e:
        print("alerta video: erro registrando:", e, flush=True)


def _vigiar_video(pid, pasta, d, forcar=False):
    """Depois da musica entregue: junta as fotos do pacote, monta e
    entrega o video. Sem as fotos todas, avisa UMA vez que o video
    sai ainda hoje (a resposta que ele pediu) e segue vigiando."""
    arq = os.path.join(pasta, "pedido.json")
    if d.get("video_entregue"):
        return
    n = _video_fotos_pedido(d)
    if not n:
        return
    if not forcar:
        if time.time() - float(d.get("entregue_em") or time.time()) > 48 * 3600:
            if not d.get("video_expirado"):
                d["video_expirado"] = True
                json.dump(d, open(arq, "w"), ensure_ascii=False)
                print("vigia video:", pid, "48h sem as fotos; fica manual", flush=True)
            return
        agora = time.time()
        if agora - _ULTIMA_LEITURA.get(pid + ":vid", 0) < 240:
            return
        _ULTIMA_LEITURA[pid + ":vid"] = agora
    tel = "".join(c for c in str(d.get("telefone") or "") if c.isdigit())
    if d.get("_contact_id"):
        msgs = _conversa_por_contato(d["_contact_id"], 0)
    else:
        _cid, msgs = _conversa_do_telefone(tel, str(d.get("conexao") or ""), 0)
    if not msgs:
        return
    itens = _fotos_da_conversa(d, msgs, n)
    fotos = _baixar_fotos(pasta, itens, n,
                          d.get("comprovantes_hashes") or ())
    print("vigia video:", pid, "| pacote:", n, "fotos | aproveitadas:",
          len(fotos), flush=True)
    if len(fotos) < n:
        if not d.get("video_avisado"):
            _enviar_texto(tel, d.get("conexao"),
                          "Sua m\u00fasica j\u00e1 chegou! \u2764\ufe0f\U0001f3b6 "
                          "E o seu v\u00eddeo com as fotos ser\u00e1 enviado "
                          "ainda hoje \U0001f3ac")
            d["video_avisado"] = True
            json.dump(d, open(arq, "w"), ensure_ascii=False)
            print("vigia video:", pid, "avisado: video ainda hoje", flush=True)
        return
    audio = os.path.join(pasta, "completa.mp3")
    if not os.path.exists(audio):
        print("vigia video:", pid, "sem completa.mp3 pra trilha", flush=True)
        if not d.get("video_alertado"):
            d["video_alertado"] = True
            json.dump(d, open(arq, "w"), ensure_ascii=False)
            _alertar_video(d, "fotos completas mas falta a completa.mp3")
        return
    saida = os.path.join(pasta, "video.mp4")
    try:
        if not os.path.exists(saida):
            _montar_video(pasta, fotos, audio, saida)
        _entregar_video(d, pid)
    except Exception as e:
        print("vigia video:", pid, "erro montando/entregando:", e, flush=True)
        if not d.get("video_alertado"):
            d["video_alertado"] = True
            json.dump(d, open(arq, "w"), ensure_ascii=False)
            _alertar_video(d, ("fotos completas mas o video falhou: "
                               + str(e))[:220])
        return
    d = json.load(open(arq))
    d["video_entregue"] = True
    d["video_em"] = time.time()
    json.dump(d, open(arq, "w"), ensure_ascii=False)
    print("vigia video:", pid, "VIDEO ENTREGUE", flush=True)



def _achar_pedido_do_telefone(tel):
    """Acha o pedido de um telefone varrendo as pastas (diagnostico e
    teste do video). Retorna (pid, dict) do mais recente ou (None, None)."""
    tel = "".join(c for c in str(tel or "") if c.isdigit())
    if len(tel) <= 11:
        tel = "55" + tel
    melhor = (None, None)
    if not os.path.isdir(PEDIDOS):
        return melhor
    for nome in os.listdir(PEDIDOS):
        arq = os.path.join(PEDIDOS, nome, "pedido.json")
        if not os.path.exists(arq):
            continue
        try:
            d = json.load(open(arq))
        except Exception:
            continue
        ptel = "".join(c for c in str(d.get("telefone") or "") if c.isdigit())
        if len(ptel) <= 11 and ptel:
            ptel = "55" + ptel
        if ptel == tel:
            if melhor[1] is None or float(d.get("previa_em") or 0) >= float(melhor[1].get("previa_em") or 0):
                melhor = (nome, d)
    return melhor

def _video_manual(corpo):
    """Monta um trabalho de video pra um cliente cuja musica ja foi
    entregue (inclusive por resgate manual, fora do fluxo da vigia):
    cria um pedido so de video, aproveita a musica do pedido indicado
    (ou do pedido achado pelo telefone) e dispara a producao."""
    tel = "".join(c for c in str(corpo.get("telefone") or "") if c.isdigit())
    if len(tel) <= 11:
        tel = "55" + tel
    fotos_n = int(corpo.get("fotos") or 0)
    pid = hashlib.sha256(f"video:{tel}:{time.time()}".encode()).hexdigest()[:12]
    pasta = os.path.join(PEDIDOS, pid)
    os.makedirs(pasta, exist_ok=True)
    pid_musica = str(corpo.get("pid_musica") or "")
    if not pid_musica:
        achado, _d = _achar_pedido_do_telefone(tel)
        if achado:
            pid_musica = achado
    origem = os.path.join(PEDIDOS, pid_musica, "completa.mp3") if pid_musica else ""
    if origem and os.path.exists(origem):
        shutil.copy(origem, os.path.join(pasta, "completa.mp3"))
    # v31: o trabalho manual herda os comprovantes ja conferidos de
    # todos os pedidos deste telefone (era o buraco do caso Luzia: o
    # pedido so-de-video nascia sem a lista e dependia do 'pular').
    vistos_herdados, hashes_herdados = set(), set()
    if os.path.isdir(PEDIDOS):
        for nome in os.listdir(PEDIDOS):
            arq_o = os.path.join(PEDIDOS, nome, "pedido.json")
            if not os.path.exists(arq_o):
                continue
            try:
                outro = json.load(open(arq_o))
            except Exception:
                continue
            otel = "".join(c for c in str(outro.get("telefone") or "")
                           if c.isdigit())
            if len(otel) <= 11 and otel:
                otel = "55" + otel
            if otel == tel:
                vistos_herdados |= set(outro.get("comprovantes_vistos") or [])
                hashes_herdados |= set(outro.get("comprovantes_hashes") or [])
    d = {"telefone": tel, "tipo": "video", "estado": "pago",
         "comprovantes_vistos": sorted(vistos_herdados),
         "comprovantes_hashes": sorted(hashes_herdados),
         "fotos_pular": int(corpo.get("pular") or 0),
         "completa_entregue": True, "entregue_em": time.time(),
         "video_fotos": fotos_n, "conexao": "977192347",
         "base_url": "https://ponte-musica-ws.onrender.com"}
    esc = _achar_contato(tel, "977192347")
    if esc and esc.get("contact_id"):
        d["_contact_id"] = esc["contact_id"]
    json.dump(d, open(os.path.join(pasta, "pedido.json"), "w"),
              ensure_ascii=False)
    threading.Thread(target=_vigiar_video, args=(pid, pasta, d, True),
                     daemon=True).start()
    return {"id": pid, "telefone": tel, "video_fotos": fotos_n,
            "musica_de": pid_musica or None,
            "tem_musica": bool(origem and os.path.exists(origem))}

def _vigiar_pedido(pid, pasta):
    # v37: trava por pedido. No teste de 26/12 o webhook do fluxo e o ciclo
    # normal da vigia processaram o MESMO pedido em paralelo: a geracao e a
    # entrega rodaram duas vezes (2 audios quase iguais + mensagem de
    # entrega duplicada). Com a trava, o segundo disparo do mesmo pedido e
    # ignorado enquanto o primeiro esta em curso.
    trava = _trava_vigia(pid)
    if not trava.acquire(blocking=False):
        print("vigia:", pid, "ja em processamento; disparo duplicado ignorado", flush=True)
        return
    try:
        _vigiar_pedido_corpo(pid, pasta)
    finally:
        trava.release()

def _vigiar_pedido_corpo(pid, pasta):
    arq = os.path.join(pasta, "pedido.json")
    d = json.load(open(arq))
    if d.get("pago_pendente_geracao") and not d.get("completa_entregue"):
        _gerar_e_entregar_direto(pid, pasta)
        return
    if d.get("completa_entregue"):
        if not d.get("video_entregue") and _video_fotos_pedido(d):
            try:
                _vigiar_video(pid, pasta, d)
            except Exception as e:
                print("vigia:", pid, "erro no video:", e, flush=True)
            d = json.load(open(arq))
        _vigiar_reajuste(pid, pasta, d)
        return
    if time.time() - float(d.get("previa_em") or 0) > 24 * 3600:
        d["estado"] = "expirado_sem_comprovante"
        json.dump(d, open(arq, "w"), ensure_ascii=False)
        print("vigia:", pid, "expirou sem comprovante", flush=True)
        return
    pend = d.get("pendente_reavaliar")
    if pend and pend.get("leitura"):
        ok_r, motivo_r, _cod_r = _conferiu(d, pend["leitura"])
        print("vigia:", pid, "reavaliacao do comprovante:", ok_r, "|", motivo_r, flush=True)
        if ok_r:
            if not os.path.exists(os.path.join(pasta, "completa.mp3")):
                if d.get("tipo") == "direto":
                    d["pago_pendente_geracao"] = True
                    d.pop("pendente_reavaliar", None)
                    json.dump(d, open(arq, "w"), ensure_ascii=False)
                    _gerar_e_entregar_direto(pid, pasta)
                else:
                    print("vigia:", pid, "reavaliacao ok, mas a completa sumiu", flush=True)
                return
            d["estado"] = "pago"
            d.pop("pendente_reavaliar", None)
            json.dump(d, open(arq, "w"), ensure_ascii=False)
            entregar_completa(d, pid)
            d = json.load(open(arq))
            d["completa_entregue"] = True
            d["entregue_em"] = time.time()
            json.dump(d, open(arq, "w"), ensure_ascii=False)
            print("vigia:", pid, "COMPLETA ENTREGUE (reavaliacao)", flush=True)
            return
    agora = time.time()
    if agora - _ULTIMA_LEITURA.get(pid, 0) < 240:
        return  # economia de cota (v16): rele a conversa no maximo a cada ~4 min
    _ULTIMA_LEITURA[pid] = agora
    tel = "".join(c for c in str(d.get("telefone") or "") if c.isdigit())
    base = int(d.get("msgs_base") or 0)
    inicio = max(0, base - 5)  # le so o rabo da conversa, com folga de 5
    if d.get("_contact_id"):
        _cid, msgs = d["_contact_id"], _conversa_por_contato(d["_contact_id"], inicio)
    else:
        _cid, msgs = _conversa_do_telefone(tel, str(d.get("conexao") or ""), inicio)
    if not msgs:
        return
    novas = msgs[max(0, base - inicio):]
    vistos = set(d.get("comprovantes_vistos") or [])
    for msg in novas:
        cand = _midia_candidata(msg)
        if not cand:
            continue
        fonte, ref = cand
        marca = hashlib.sha256(ref.encode()).hexdigest()[:16]
        if marca in vistos:
            continue
        if not os.environ.get("OPENAI_API_KEY", "").strip():
            print("vigia:", pid, "comprovante chegou, mas falta OPENAI_API_KEY no Render", flush=True)
            return
        vistos |= _marcas_midia(msg, ref)
        d["comprovantes_vistos"] = sorted(vistos)
        json.dump(d, open(arq, "w"), ensure_ascii=False)
        eh_pdf = False
        try:
            url = ref if fonte == "url" else _link_da_midia(ref)
            if not url:
                print("vigia:", pid, "midia sem link (message_id", ref, ")", flush=True)
                continue
            img = _baixar_midia(url)
            # v31: hash dos bytes do comprovante lido — a coleta do video
            # exclui o mesmo arquivo mesmo se ele voltar com outra ref.
            hashes = set(d.get("comprovantes_hashes") or [])
            hashes.add(hashlib.sha256(img).hexdigest())
            d["comprovantes_hashes"] = sorted(hashes)
            json.dump(d, open(arq, "w"), ensure_ascii=False)
            eh_pdf = img[:4] == b"%PDF" or url.lower().split("?")[0].endswith(".pdf")
            ok, motivo, codigo, leitura = _conferiu_com_releitura(d, img)
        except Exception as e:
            if eh_pdf:
                print("vigia:", pid, "PDF nao lido automaticamente; conferir a mao:", e, flush=True)
            else:
                print("vigia:", pid, "erro lendo comprovante:", e, flush=True)
            continue
        print("vigia:", pid, "comprovante lido:", json.dumps(leitura, ensure_ascii=False)[:300],
              "| conferiu:", ok, "|", motivo, flush=True)
        if not ok and codigo == "valor":
            # DETALHE 2 dele (22/12): pagamentos PARCIAIS do mesmo pedido
            # se SOMAM. A ponte julgava cada comprovante sozinho e cobrou
            # diferenca indevida do Joao Batista (24,44 + 5,00 num pedido
            # de 24,99: ela leu o 2o sozinho e cobrou 19,49). Parcial nao
            # e erro do cliente: acumula, avisa so a falta REAL e, quando
            # a soma fecha o total, confirma sem falar de diferenca.
            vl = _valor_num(leitura.get("valor"))
            esp = _valor_num(d.get("valor"))
            if vl and esp and 0 < vl < esp - 0.01:
                acum = round(float(d.get("pago_parcial") or 0) + vl, 2)
                d["pago_parcial"] = acum
                falta = round(esp - acum, 2)
                if falta > 0.01:
                    d["pendente_reavaliar"] = {"marca": marca, "leitura": leitura,
                                               "codigo": codigo, "em": time.time()}
                    json.dump(d, open(arq, "w"), ensure_ascii=False)
                    _avisar_parcial(d, vl, acum, falta)
                    continue
                ok = True
                print("vigia:", pid, "parciais somados fecharam o total:", acum, flush=True)
        if not ok:
            d["pendente_reavaliar"] = {"marca": marca, "leitura": leitura,
                                       "codigo": codigo, "em": time.time()}
            json.dump(d, open(arq, "w"), ensure_ascii=False)
            _avisar_nao_conferiu(d, leitura, codigo)
            continue
        if not os.path.exists(os.path.join(pasta, "completa.mp3")):
            if d.get("tipo") == "direto":
                # Cliente pagou direto (sem previa): o Pix ja conferiu,
                # entao gera a musica AGORA e entrega em seguida.
                d["pago_pendente_geracao"] = True
                d.pop("pendente_reavaliar", None)
                json.dump(d, open(arq, "w"), ensure_ascii=False)
                _gerar_e_entregar_direto(pid, pasta)
                return
            d["estado"] = "pago_sem_arquivo"
            json.dump(d, open(arq, "w"), ensure_ascii=False)
            print("vigia:", pid, "Pix conferiu, mas a completa sumiu do disco!", flush=True)
            return
        d["estado"] = "pago"
        d.pop("pendente_reavaliar", None)
        json.dump(d, open(arq, "w"), ensure_ascii=False)
        entregar_completa(d, pid)
        d = json.load(open(arq))
        d["completa_entregue"] = True
        d["entregue_em"] = time.time()
        json.dump(d, open(arq, "w"), ensure_ascii=False)
        print("vigia:", pid, "COMPLETA ENTREGUE", flush=True)
        return

def _avisar_parcial(d, ultimo, acumulado, falta):
    """DETALHE 2: o cliente pagou PARTE do pedido. Avisa quanto falta de
    verdade (total - soma dos parciais), sem tratar parcial como erro.
    Maximo de 2 avisos por pedido, igual aos demais avisos da ponte."""
    tel = "".join(c for c in str(d.get("telefone") or "") if c.isdigit())
    if len(tel) <= 11:
        tel = "55" + tel
    if int(d.get("avisos_falha") or 0) >= 2:
        print("vigia: aviso parcial suprimido (limite de 2/pedido):", tel, flush=True)
        return
    d["avisos_falha"] = int(d.get("avisos_falha") or 0) + 1
    try:
        if d.get("id"):
            _arq = os.path.join(PEDIDOS, str(d["id"]), "pedido.json")
            if os.path.exists(_arq):
                _atual = json.load(open(_arq))
                _atual["avisos_falha"] = d["avisos_falha"]
                json.dump(_atual, open(_arq, "w"), ensure_ascii=False)
    except Exception:
        pass
    texto = (f"Recebi seu Pix de R$ {_valor_fmt(ultimo)} ❤️ Somando com o que você "
             f"já tinha pago, falta R$ {_valor_fmt(falta)} pra fechar os "
             f"R$ {_valor_fmt(float(d.get('valor') or 0))} do seu pedido. Faz o Pix "
             f"do restante e me manda o comprovante que eu já te entrego sua "
             f"música completa 🎶")
    iid, _fid = descobrir_ids(d.get("conexao") or "977192347")
    resp = mcp("tools/call", {"name": "zapdata_send_message", "arguments": {
        "phone": tel, "channel_id": iid, "type": "text", "text": texto}})
    print("vigia: aviso de pagamento parcial", tel, json.dumps(resp)[:250], flush=True)


def _avisar_nao_conferiu(d, leitura, codigo=None):
    """Decisão dele (21/12): quando o comprovante NÃO confere, a PONTE avisa
    o cliente na conversa com o motivo real — sem isso, a atendente já disse
    'em produção' e o cliente fica achando que o Pix falso passou."""
    tel = "".join(c for c in str(d.get("telefone") or "") if c.isdigit())
    if len(tel) <= 11:
        tel = "55" + tel
    # v24: no maximo 2 avisos de nao-conferencia por pedido. Alem disso a
    # ponte fica em silencio e o caso e de conferencia manual — insistir
    # no cliente foi o que fez a cliente Maria Eva desistir em 22/12.
    if int(d.get("avisos_falha") or 0) >= 2:
        print("vigia: aviso suprimido (limite de 2/pedido); conferir a mao:", tel, flush=True)
        return
    d["avisos_falha"] = int(d.get("avisos_falha") or 0) + 1
    try:
        if d.get("id"):
            _arq = os.path.join(PEDIDOS, str(d["id"]), "pedido.json")
            if os.path.exists(_arq):
                _atual = json.load(open(_arq))
                _atual["avisos_falha"] = d["avisos_falha"]
                json.dump(_atual, open(_arq, "w"), ensure_ascii=False)
    except Exception:
        pass
    fav_lido = str(leitura.get("favorecido") or "").strip()
    fav_esp = str(d.get("favorecido") or FAVORECIDO_PADRAO).strip()
    try:
        v_lido = float(leitura.get("valor")) if leitura.get("valor") is not None else None
    except Exception:
        v_lido = None
    try:
        v_esp = float(d.get("valor")) if d.get("valor") is not None else None
    except Exception:
        v_esp = None
    if not leitura.get("legivel", True):
        texto = ("Oi! Recebi a foto do comprovante, mas ela ficou difícil de ler daqui 😅 "
                 "Me manda de novo, bem nítida, mostrando o valor e o nome de quem recebeu? "
                 "Aí eu confirmo e já te entrego sua música ❤️🎶")
    elif codigo == "data":
        quando = str(leitura.get("data") or "").strip()
        if quando:
            texto = (f"Conferi aqui ❤️ Esse comprovante é de {quando} — e o pagamento desse "
                     f"pedido precisa ser de hoje. Se você fez o Pix agora, me manda o "
                     f"comprovante desse pagamento de hoje que eu já te entrego sua música 🎶")
        else:
            texto = ("Conferi aqui e não consegui identificar a data nesse comprovante ❤️ "
                     "Me manda a foto completa dele, mostrando a data, que eu confirmo "
                     "e já te entrego 🎶")
    elif fav_lido and fav_esp and not _fav_bate(fav_lido, fav_esp):
        texto = (f"Conferi aqui e ainda não consegui confirmar esse pagamento ❤️ "
                 f"No comprovante que você mandou, quem recebeu aparece como {fav_lido}, "
                 f"e o nosso favorecido é {fav_esp}. Dá uma olhadinha e me manda o comprovante "
                 f"do Pix pra nossa chave que eu te entrego na hora 🎶")
    elif v_esp is not None and (v_lido is None or v_lido < v_esp - 0.01):
        if v_lido is None:
            texto = ("Conferi aqui e não consegui identificar o valor nesse comprovante ❤️ "
                     "Me manda a foto de novo, mostrando bem o valor e o nome de quem recebeu, "
                     "que eu confirmo e já te entrego 🎶")
        else:
            falta = v_esp - v_lido
            texto = (f"Conferi aqui ❤️ No comprovante o valor aparece como R$ {_valor_fmt(v_lido)}, "
                     f"e o do seu pedido é R$ {_valor_fmt(v_esp)} — ficou faltando R$ {_valor_fmt(falta)}. "
                     f"Faz o Pix do restante e me manda o comprovante que eu já te entrego sua música completa 🎶")
    else:
        texto = ("Conferi aqui e ainda não consegui confirmar esse pagamento com esse comprovante ❤️ "
                 "Confere se é o comprovante desse pedido e me manda de novo? 🎶")
    iid, _fid = descobrir_ids(d.get("conexao") or "977192347")
    resp = mcp("tools/call", {"name": "zapdata_send_message", "arguments": {
        "phone": tel, "channel_id": iid, "type": "text", "text": texto}})
    print("vigia: aviso de nao conferencia", tel, json.dumps(resp)[:250], flush=True)

def _conversa_por_contato(cid, desde=0):
    return _ler_msgs(cid, desde)

def _ts_sp(texto):
    """'2026-12-21 07:41:55' (America/Sao_Paulo) -> epoch, ou None."""
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        return datetime.strptime(str(texto).strip(), "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=ZoneInfo("America/Sao_Paulo")).timestamp()
    except Exception:
        return None

def _parse_ficha(ficha, textos_antes, textos_cliente_antes=None):
    """Extrai os campos de uma ficha + a ULTIMA letra antes dela.
    Retorna dict ou None (sem estilo ou sem letra)."""
    def _linha(padrao, texto):
        mm = re.search(padrao, texto, re.I | re.M)
        return mm.group(1).strip().strip("*").strip() if mm else ""
    estilo = (_linha(r"ESTILO\s+MUSICAL\s*:\s*(.+)", ficha)
              or _linha(r"ESTILO\s*:\s*(.+)", ficha))
    if not estilo:
        return None
    voz = _linha(r"VOZ\s*:\s*(.+)", ficha)
    nome = _linha(r"FICHA\s*[—\-–]\s*(.+)", ficha)
    letra = ""
    m = re.search(r"(?is)LETRA\s*:\s*(.+)$", ficha)
    if m and len(m.group(1).strip()) >= 80:
        letra = m.group(1).strip()
    else:
        for t in textos_antes:
            up = t.upper()
            if "PACOTE" in up or "PAGAMENTO" in up or "COMPROVANTE" in up or "R$" in t:
                continue
            if len(t) < 200 or (t.count("\n") + 1) < 5:
                continue
            letra = t.strip()  # fica a ultima: a versao aprovada
        if not letra:
            for t in (textos_cliente_antes or []):
                if _eh_letra_cliente(t):
                    letra = t.strip()  # letra do cliente (opcao 2)
    if not letra:
        return None
    campos = {"letra": letra, "estilo": estilo}
    if voz:
        campos["voz"] = voz
    if nome:
        campos["titulo"] = "Para " + nome
    pacote_txt = _linha(r"Pacote\s*:\s*(.+)", ficha)
    if pacote_txt:
        campos["pacote"] = pacote_txt
    bruto = (_linha(r"Total\s*:\s*R\$\s*([\d\.,]+)", ficha)
             or _linha(r"R\$\s*([\d\.,]+)", pacote_txt or ficha))
    if bruto:
        try:
            campos["valor"] = float(bruto.replace(".", "").replace(",", "."))
        except Exception:
            pass
    chave_pix = _linha(r"Chave Pix\s*:\s*(.+)", ficha)
    if chave_pix:
        campos["chave_pix"] = chave_pix
    fav = _linha(r"Favorecido\s*:\s*(.+)", ficha)
    if fav:
        campos["favorecido"] = fav
    vfotos = _video_fotos_de(pacote_txt, ficha, campos.get("valor"))
    if vfotos:
        campos["video_fotos"] = vfotos
    return campos

def _pedido_previa_ativo(tel):
    """Ja existe pedido de PREVIA aguardando pra esse telefone?
    (Nesse caso quem manda e a previa; o direto nao registra.)"""
    if not os.path.isdir(PEDIDOS):
        return False
    for nome in os.listdir(PEDIDOS):
        arq = os.path.join(PEDIDOS, nome, "pedido.json")
        if not os.path.exists(arq):
            continue
        try:
            d = json.load(open(arq))
        except Exception:
            continue
        if (d.get("telefone") == tel and d.get("tipo") != "direto"
                and d.get("estado") == "aguardando_comprovante"):
            return True
    return False

def _gerar_e_entregar_direto(pid, pasta):
    """Pedido direto com o Pix conferido: gera a musica agora e entrega."""
    arq = os.path.join(pasta, "pedido.json")
    d = json.load(open(arq))
    try:
        _gerar_completas(d, pasta, pid)
    except Exception as e:
        d["tentativas_geracao"] = int(d.get("tentativas_geracao") or 0) + 1
        if d["tentativas_geracao"] >= 3:
            d["estado"] = "pago_manual"
            d.pop("pago_pendente_geracao", None)
            print("vigia:", pid, "geracao falhou 3x; fica pra producao manual:", e, flush=True)
        else:
            print("vigia:", pid, "geracao falhou (tentativa",
                  d["tentativas_geracao"], "):", e, flush=True)
        json.dump(d, open(arq, "w"), ensure_ascii=False)
        return
    d["estado"] = "pago"
    d.pop("pago_pendente_geracao", None)
    json.dump(d, open(arq, "w"), ensure_ascii=False)
    entregar_completa(d, pid)
    d = json.load(open(arq))
    d["completa_entregue"] = True
    d["entregue_em"] = time.time()
    json.dump(d, open(arq, "w"), ensure_ascii=False)
    print("vigia:", pid, "COMPLETA DIRETA ENTREGUE", flush=True)

def _intencao_previa(texto):
    """O cliente aceitou a previa, em qualquer palavra? (depois da ficha,
    'sim', 'quero', 'manda um pedaco' valem tanto quanto a frase exata)"""
    t = _norm_txt(texto).lower().strip(" .!❤🎶")
    if not t:
        return False
    if (t == "nao" or t.startswith("nao ") or "nao quero" in t
            or "sem previa" in t or "vou pagar" in t or "ja paguei" in t
            or ("pagar" in t and "previa" not in t)):
        return False
    if "previa" in t:
        return True
    curtas = {"sim", "quero", "pode", "aceito", "bora", "ok", "isso",
              "desejo", "s", "sim quero", "quero sim", "pode ser", "manda",
              "pode mandar", "quero ouvir", "quero escutar", "ouvir",
              "quero uma", "manda um pedaco", "quero um pedaco"}
    if t in curtas:
        return True
    for frase in ("quero ouvir", "quero escutar", "pedaco", "trecho",
                  "trechinho", "manda um", "como ficou", "quero ver"):
        if frase in t:
            return True
    if t.startswith("sim") and len(t) <= 24:
        return True
    return False

def _cancelar_direto(cid, msgs_base):
    """Um pedido direto desta ficha perde o lugar quando a previa dispara:
    quem entrega passa a ser o pedido da previa (nada de entrega dobrada)."""
    if not os.path.isdir(PEDIDOS):
        return
    for nome in os.listdir(PEDIDOS):
        arq = os.path.join(PEDIDOS, nome, "pedido.json")
        if not os.path.exists(arq):
            continue
        try:
            d = json.load(open(arq))
        except Exception:
            continue
        if (d.get("tipo") == "direto" and d.get("_contact_id") == cid
                and int(d.get("msgs_base") or 0) == msgs_base
                and d.get("estado") == "aguardando_comprovante"):
            d["estado"] = "substituido_previa"
            json.dump(d, open(arq, "w"), ensure_ascii=False)
            print("intencao: direto substituido pela previa", nome, flush=True)

def _disparar_se_intencao(msgs, idx_full, tel, cid, ficha_txt, textos, pos):
    """Ficha + aceitacao do cliente depois dela = dispara a previa sozinho.
    Nao dispara se ja chegou midia (comprovante) depois da ficha — nesse
    caso quem cuida e a vigia geral do pagamento direto."""
    if not ENVIA_PREVIA:
        return False
    ficha_em = _ts_sp(msgs[idx_full].get("em")) or time.time()
    if time.time() - ficha_em > 6 * 3600:
        return False
    for m in msgs[idx_full + 1:]:
        # Previa ja entregue nesta ficha (ex.: pelo mini-fluxo): nao gera
        # outra. E o que permite reabrir a janela apos deploy (disco
        # zerado) sem duplicar a previa de quem ja recebeu.
        txt = str(m.get("texto") or "")
        if "Sua prévia chegou" in txt or TEXTO_ENTREGA_COMPLETA in txt:
            return False
        if m.get("de") == "cliente" and m.get("tipo") in ("image", "document", "file", "video"):
            return False
    achou = False
    for m in msgs[idx_full + 1:]:
        if m.get("de") != "cliente" or m.get("tipo") != "text":
            continue
        if _intencao_previa(str(m.get("texto") or "")):
            achou = True
            break
    if not achou:
        return False
    campos = _parse_ficha(ficha_txt, [x[1] for x in textos[:pos]],
                          [str(m.get("texto") or "") for m in msgs[:idx_full]
                           if m.get("tipo") == "text" and m.get("de") == "cliente"])
    if not campos or not campos.get("valor"):
        print("intencao: ficha sem campos completos, nao disparei", tel, flush=True)
        return False
    pedido = {**campos, "telefone": tel, "conexao": "Music Studio",
              "_contact_id": cid,
              "base_url": "https://ponte-musica-ws.onrender.com"}
    threading.Thread(target=processar, args=(pedido,), daemon=True).start()
    print("intencao: PREVIA DISPARADA pela ponte (sem frase exata)", tel, flush=True)
    return True

DESCOBERTA_ARQ = os.path.join(PEDIDOS, "_descoberta.json")
TEXTO_ENTREGA_COMPLETA = "Essa é a sua música COMPLETA"

# ---------- v18: aviso instantaneo de comprovante (pedido dele) ----------
# A varredura (descoberta) anda devagar DE PROPOSITO pra caber na cota:
# quem paga direto esperava 10-20 min (caso Marcelo, 21/12: ficha 17:37,
# Pix 17:47 e nada ate as 18:06). Com o fluxo de midia da ZapData
# chamando esta rota, a ponte le SO a conversa de quem acabou de mandar
# foto/documento, registra o direto e forca a vigia NA HORA. Custo de
# cota: ~1 leitura por evento. A varredura segue como rede de seguranca.
_WEBHOOK_COOLDOWN = {}
_WEBHOOK_LOCK = threading.Lock()


# ---------- v32: ficha pulada nunca mais em silencio (caso Genildo) ----------
# 22/12 23:02: ficha perfeita no formato, mas o texto do cliente era
# testemunho em prosa (sem secoes) e a atendente nao mandou letra criada:
# _parse_ficha devolveu None, a descoberta ja tinha marcado a ficha como
# vista e o pedido nunca nasceu — cliente pagou e ninguem ficou sabendo.
# Agora: (1) ficha so e marcada vista DEPOIS de registrada/entregue;
# (2) ficha sem letra reconhecivel vira pedido visivel "ficha_sem_letra"
# (nao gera, nao cobra) + alerta em GET /alertas; (3) a cada ciclo a
# descoberta tenta de novo: se a letra aparecer na conversa, o pedido e
# promovido pra aguardando_comprovante com o msgs_base original, e o
# comprovante ja enviado e conferido normalmente.
def _registrar_alerta(reg, tel, motivo, ficha_txt):
    alertas = reg.setdefault("alertas", [])
    chave = hashlib.sha256((tel + motivo + (ficha_txt or "")[:200]).encode()).hexdigest()[:16]
    if any(a.get("chave") == chave for a in alertas):
        return
    alertas.append({"chave": chave, "telefone": tel, "motivo": motivo,
                    "quando": time.time(),
                    "ficha_inicio": (ficha_txt or "")[:160].replace("\n", " ")})
    reg["alertas"] = alertas[-50:]
    print("ALERTA descoberta:", tel, motivo, flush=True)

def _pedido_ficha_sem_letra(pid, pasta, tel, cid, idx_full, ficha_em, ficha_txt, motivo):
    os.makedirs(pasta, exist_ok=True)
    arq = os.path.join(pasta, "pedido.json")
    if os.path.exists(arq):
        try:
            atual = json.load(open(arq))
            if atual.get("estado") != "ficha_sem_letra":
                return  # ja promovido/registrado de verdade
        except Exception:
            pass
    d = {"id": pid, "tipo": "direto", "telefone": tel, "conexao": "Music Studio",
         "_contact_id": cid, "estado": "ficha_sem_letra", "motivo": motivo,
         "msgs_base": idx_full + 1, "previa_em": ficha_em,
         "base_url": "https://ponte-musica-ws.onrender.com",
         "comprovantes_vistos": [], "tentativas_geracao": 0,
         "ficha_inicio": (ficha_txt or "")[:160].replace("\n", " ")}
    json.dump(d, open(arq, "w"), ensure_ascii=False)
    print("descoberta: ficha SEM LETRA registrada como alerta", pid, tel, motivo, flush=True)

_VIGIA_LOCKS = {}
_VIGIA_LOCKS_GUARD = threading.Lock()

def _trava_vigia(pid):
    with _VIGIA_LOCKS_GUARD:
        trava = _VIGIA_LOCKS.get(pid)
        if trava is None:
            trava = threading.Lock()
            _VIGIA_LOCKS[pid] = trava
        return trava

def _forcar_vigia(pid):
    _ULTIMA_LEITURA.pop(pid, None)  # ignora a economia de ~4 min da vigia
    try:
        _vigiar_pedido(pid, os.path.join(PEDIDOS, pid))
    except Exception as e:
        print("webhook-pagamento: erro na vigia forcada", pid, e, flush=True)

def _webhook_pagamento_thread(tel, cid_hook):
    with _WEBHOOK_LOCK:
        agora = time.time()
        if agora - _WEBHOOK_COOLDOWN.get(tel, 0) < 90:
            print("webhook-pagamento: cooldown", tel, flush=True)
            return
        _WEBHOOK_COOLDOWN[tel] = agora
    try:
        cid, msgs = None, []
        if cid_hook:
            cid = cid_hook
            try:
                msgs = _conversa_por_contato(cid)
            except Exception:
                msgs = []
        if not msgs:
            cid, msgs = _conversa_do_telefone(tel, "Music Studio")
        if not msgs:
            print("webhook-pagamento: conversa vazia", tel, flush=True)
            return
        textos = [(i, str(m.get("texto") or "")) for i, m in enumerate(msgs)
                  if m.get("tipo") == "text" and m.get("de") in ("atendente", "automacao")]
        ultima_ficha = max((i for i, t in textos
                            if "PACOTE" in t.upper() and "ESTILO" in t.upper()),
                           default=None)
        if ultima_ficha is None:
            print("webhook-pagamento: sem ficha na conversa", tel, flush=True)
            return
        pos = [i for i, (ix, _t) in enumerate(textos) if ix == ultima_ficha][0]
        t = textos[pos][1]
        if any(TEXTO_ENTREGA_COMPLETA in str(m.get("texto") or "")
               for m in msgs[ultima_ficha + 1:]):
            print("webhook-pagamento: ja entregue", tel, flush=True)
            return
        if _pedido_previa_ativo(tel):
            for nome in os.listdir(PEDIDOS):
                pj = os.path.join(PEDIDOS, nome, "pedido.json")
                if not os.path.exists(pj):
                    continue
                try:
                    dd = json.load(open(pj))
                except Exception:
                    continue
                if (str(dd.get("telefone")) == tel
                        and dd.get("tipo") != "direto"
                        and dd.get("estado") == "aguardando_comprovante"):
                    print("webhook-pagamento: forcando vigia da previa",
                          tel, dd.get("id"), flush=True)
                    _forcar_vigia(str(dd.get("id")))
                    return
            return
        mid = str(msgs[ultima_ficha].get("message_id") or "")
        chave_ficha = mid or hashlib.sha256((tel + t).encode()).hexdigest()[:16]
        try:
            reg = json.load(open(DESCOBERTA_ARQ)) if os.path.exists(DESCOBERTA_ARQ) else {}
        except Exception:
            reg = {}
        intencoes = set(reg.get("intencoes") or [])
        if (chave_ficha not in intencoes
                and _disparar_se_intencao(msgs, ultima_ficha, tel, cid, t, textos, pos)):
            intencoes.add(chave_ficha)
            reg["intencoes"] = sorted(intencoes)
            _cancelar_direto(cid, ultima_ficha + 1)
            try:
                json.dump(reg, open(DESCOBERTA_ARQ, "w"), ensure_ascii=False)
            except Exception:
                pass
            print("webhook-pagamento: intencao de previa disparada", tel, flush=True)
            return
        pid = "d" + hashlib.sha256((tel + chave_ficha).encode()).hexdigest()[:11]
        pasta = os.path.join(PEDIDOS, pid)
        pj = os.path.join(pasta, "pedido.json")
        if not os.path.exists(pj):
            campos = _parse_ficha(t, [x[1] for x in textos[:pos]],
                                  [str(m.get("texto") or "") for m in msgs[:ultima_ficha]
                                   if m.get("tipo") == "text" and m.get("de") == "cliente"])
            if not campos or not campos.get("valor"):
                motivo = "ficha sem letra reconhecivel" if not campos else "ficha sem valor"
                ficha_em = _ts_sp(msgs[ultima_ficha].get("em")) or time.time()
                _pedido_ficha_sem_letra(pid, pasta, tel, cid, ultima_ficha,
                                        ficha_em, t, motivo)
                _registrar_alerta(reg, tel, motivo, t)
                try:
                    json.dump(reg, open(DESCOBERTA_ARQ, "w"), ensure_ascii=False)
                except Exception:
                    pass
                print("webhook-pagamento: ficha incompleta virou alerta", tel, motivo, flush=True)
                return
            os.makedirs(pasta, exist_ok=True)
            ficha_em = _ts_sp(msgs[ultima_ficha].get("em")) or time.time()
            d = {**campos, "id": pid, "tipo": "direto",
                 "telefone": tel, "conexao": "Music Studio",
                 "_contact_id": cid,
                 "estado": "aguardando_comprovante",
                 "msgs_base": ultima_ficha + 1,
                 "previa_em": ficha_em,
                 "base_url": "https://ponte-musica-ws.onrender.com",
                 "comprovantes_vistos": [], "tentativas_geracao": 0}
            json.dump(d, open(pj, "w"), ensure_ascii=False)
            fv = set(reg.get("fichas_vistas") or [])
            fv.add(chave_ficha)
            reg["fichas_vistas"] = sorted(fv)
            try:
                json.dump(reg, open(DESCOBERTA_ARQ, "w"), ensure_ascii=False)
            except Exception:
                pass
            print("webhook-pagamento: pedido direto registrado", pid, tel,
                  "valor", campos.get("valor"), flush=True)
        _forcar_vigia(pid)
    except Exception as e:
        print("webhook-pagamento: erro", tel, e, flush=True)

def descoberta():
    """Vigia geral (v11, pedido dele): enxerga FICHAS novas nas conversas da
    Music Studio mesmo sem previa e registra um pedido 'direto' ancorado na
    ficha. A vigia de comprovantes confere o Pix e, se conferir, gera e
    entrega — cliente que paga direto tambem fica automatizado.
    So valem fichas nascidas depois que a vigia geral ligou (nada de
    reentregar pedido antigo que ele ja produziu na mao)."""
    try:
        reg = json.load(open(DESCOBERTA_ARQ)) if os.path.exists(DESCOBERTA_ARQ) else {}
    except Exception:
        reg = {}
    if "desde" not in reg:
        reg["desde"] = time.time()
    contatos_reg = reg.setdefault("contatos", {})
    fichas_vistas = set(reg.setdefault("fichas_vistas", []))
    intencoes = set(reg.setdefault("intencoes", []))
    # Economia de cota (v16): UMA pagina por ciclo, girando — a lista
    # inteira a cada ciclo queimou a cota diaria em 21/12.
    offset = int(reg.get("prox_offset") or 0)
    r = mcp("tools/call", {"name": "zapdata_crm_contacts",
                           "arguments": {"search": "", "limit": 100, "offset": offset}})
    lote = _mcp_json(r).get("contatos", [])
    reg["prox_offset"] = offset + len(lote) if len(lote) >= 100 else 0
    for c in lote:
        _cache_gravar(str(c.get("telefone") or ""), c.get("contact_id"),
                      str(c.get("conexao") or ""))
    achados = [c for c in lote if c.get("conexao") == "Music Studio"]
    novos = 0
    for c in achados:
        cid = c.get("contact_id")
        tel = "".join(ch for ch in str(c.get("telefone") or "") if ch.isdigit())
        if not cid or not tel:
            continue
        ultima = str(c.get("ultima_mensagem_em") or "")
        if ultima and contatos_reg.get(cid, {}).get("ultima") == ultima:
            continue
        try:
            msgs = _conversa_por_contato(cid)
        except Exception as e:
            print("descoberta: erro lendo conversa", tel, e, flush=True)
            continue
        if not msgs and ultima:
            # v32 (correcao de 23/12): leitura vazia de conversa que TEM
            # mensagem nova e leitura que falhou (cota pausada, ZapData
            # instavel). NAO marca o contato como visto: tenta de novo
            # no proximo ciclo. A versao antiga marcava como visto e a
            # ficha dessa conversa se perdia pra sempre.
            print("descoberta: leitura vazia de conversa ativa, vou tentar de novo", tel, flush=True)
            continue
        contatos_reg[cid] = {"ultima": ultima}
        textos = [(i, str(m.get("texto") or "")) for i, m in enumerate(msgs)
                  if m.get("tipo") == "text" and m.get("de") in ("atendente", "automacao")]
        # So a ULTIMA ficha da conversa vale: ficha refeita (correcao de
        # pacote/valor) nao pode deixar dois pedidos vigiando o mesmo Pix
        # e entregar dobrado — risco que a recuperacao pos-deploy abriria.
        ultima_ficha = max((i for i, t in textos
                            if "PACOTE" in t.upper() and "ESTILO" in t.upper()),
                           default=None)
        for pos, (idx_full, t) in enumerate(textos):
            up = t.upper()
            if "PACOTE" not in up or "ESTILO" not in up:
                continue
            if idx_full != ultima_ficha:
                continue
            mid = str(msgs[idx_full].get("message_id") or "")
            chave_ficha = mid or hashlib.sha256((tel + t).encode()).hexdigest()[:16]
            ficha_em = _ts_sp(msgs[idx_full].get("em")) or time.time()
            # Intencao de previa (v15): o cliente aceitou a previa em
            # qualquer palavra depois da ficha -> a ponte dispara sozinha,
            # sem depender da frase exata. A janela e a da ficha (6h, em
            # _disparar_se_intencao), NAO a do "desde": deploy zera o disco
            # e o "desde" renasce na hora do deploy — com a trava antiga
            # (desde - 10 min) as fichas travadas de 1h atras nunca
            # disparavam. Duplicar nao duplica: previa ja entregue ou
            # comprovante ja enviado barram em _disparar_se_intencao.
            if (chave_ficha not in intencoes
                    and _disparar_se_intencao(msgs, idx_full, tel, cid, t, textos, pos)):
                intencoes.add(chave_ficha)
                _cancelar_direto(cid, idx_full + 1)
                try:
                    reg["intencoes"] = sorted(intencoes)
                    json.dump(reg, open(DESCOBERTA_ARQ, "w"), ensure_ascii=False)
                except Exception:
                    pass
                continue  # quem manda nesta ficha e a previa
            pid = "d" + hashlib.sha256((tel + chave_ficha).encode()).hexdigest()[:11]
            pasta = os.path.join(PEDIDOS, pid)
            pj_existente = os.path.join(pasta, "pedido.json")
            estado_existente = ""
            if os.path.exists(pj_existente):
                try:
                    estado_existente = str(json.load(open(pj_existente)).get("estado") or "")
                except Exception:
                    estado_existente = ""
            if chave_ficha in fichas_vistas and estado_existente != "ficha_sem_letra":
                continue
            if any(TEXTO_ENTREGA_COMPLETA in str(m.get("texto") or "")
                   for m in msgs[idx_full + 1:]):
                fichas_vistas.add(chave_ficha)
                print("descoberta: ficha ja entregue pela ponte, ignorada", tel, flush=True)
                continue
            if ficha_em < reg["desde"] - 600:
                # Ficha anterior a este "desde" (deploy zerou o disco, ou
                # ficha antiga). Recupera SO a recente (6h) e ainda sem
                # comprovante: o pedido direto so age quando o Pix novo
                # chegar, entao nao reentrega nada ja feito na mao. Se ja
                # tem midia depois da ficha, pode ja ter pago/produzido
                # na mao (ex.: Maria, 13:07/13:12) -> continua manual.
                # E o que mantem na vigia quem recebeu a previa e ainda
                # vai pagar, mesmo depois de um deploy no meio.
                if time.time() - ficha_em > 6 * 3600:
                    fichas_vistas.add(chave_ficha)
                    continue
                if any(m.get("de") == "cliente"
                       and m.get("tipo") in ("image", "document", "file", "video")
                       for m in msgs[idx_full + 1:]):
                    # Nao marca vista: se a letra/comprovante chegarem
                    # depois, o proximo ciclo reavalia (v32).
                    _registrar_alerta(reg, tel, "ficha pos-deploy com midia ja enviada", t)
                    continue
                print("descoberta: ficha recuperada pos-deploy", tel, flush=True)
            if _pedido_previa_ativo(tel):
                print("descoberta: ficha com previa ativa; quem manda e a previa", tel, flush=True)
                continue
            campos = _parse_ficha(t, [x[1] for x in textos[:pos]],
                                   [str(m.get("texto") or "") for m in msgs[:idx_full]
                                    if m.get("tipo") == "text" and m.get("de") == "cliente"])
            if not campos or not campos.get("valor"):
                motivo = "ficha sem letra reconhecivel" if not campos else "ficha sem valor"
                _pedido_ficha_sem_letra(pid, pasta, tel, cid, idx_full,
                                        ficha_em, t, motivo)
                _registrar_alerta(reg, tel, motivo, t)
                continue
            fichas_vistas.add(chave_ficha)
            os.makedirs(pasta, exist_ok=True)
            d = {**campos, "id": pid, "tipo": "direto",
                 "telefone": tel, "conexao": "Music Studio",
                 "_contact_id": cid,
                 "estado": "aguardando_comprovante",
                 "msgs_base": idx_full + 1,
                 "previa_em": ficha_em,
                 "base_url": "https://ponte-musica-ws.onrender.com",
                 "comprovantes_vistos": [], "tentativas_geracao": 0}
            json.dump(d, open(os.path.join(pasta, "pedido.json"), "w"), ensure_ascii=False)
            novos += 1
            print("descoberta: pedido direto registrado", pid, tel,
                  "valor", campos.get("valor"), flush=True)
    reg["fichas_vistas"] = sorted(fichas_vistas)
    reg["intencoes"] = sorted(intencoes)
    try:
        json.dump(reg, open(DESCOBERTA_ARQ, "w"), ensure_ascii=False)
    except Exception:
        pass
    if novos:
        print("descoberta:", novos, "pedido(s) direto(s) novo(s)", flush=True)

def _video_pendente(d):
    """v33 (casos Raimundo e Wellington, 23/12): o laco principal so
    vigiava pedido 'aguardando_comprovante' — quando a musica era
    entregue, o estado virava 'pago' e o pedido saia da vigia pra
    sempre. Como as fotos do video chegam DEPOIS da musica, a vigia do
    video nunca rodava: video organico so saia no disparo manual.
    Agora, pedido entregue com video pendente (dentro das 48h) continua
    sendo vigiado ate o video sair."""
    if not d.get("completa_entregue") or d.get("video_entregue"):
        return False
    if not _video_fotos_pedido(d):
        return False
    ent = float(d.get("entregue_em") or 0)
    return bool(ent) and (time.time() - ent <= 48 * 3600)


def vigia_comprovantes():
    print("vigia de comprovantes ativa | visao:",
          "sim" if os.environ.get("OPENAI_API_KEY", "").strip() else "NAO (falta OPENAI_API_KEY)",
          flush=True)
    ultimo_ping = 0.0
    ciclos = 0
    while True:
        try:
            ciclos += 1
            agora = time.time()
            if agora - ultimo_ping > 540:  # auto-ping: a ponte se mantem acordada
                ultimo_ping = agora
                try:
                    urllib.request.urlopen(
                        os.environ.get("PONTE_URL", "https://ponte-musica-ws.onrender.com/"),
                        timeout=30).read()
                except Exception:
                    pass
            if ciclos % 5 == 1:  # vigia geral: descobre fichas novas a cada ~5 min
                try:
                    descoberta()
                except Exception as e:
                    print("descoberta: erro no ciclo", e, flush=True)
            if os.path.isdir(PEDIDOS):
                for nome in sorted(os.listdir(PEDIDOS)):
                    pasta = os.path.join(PEDIDOS, nome)
                    arq = os.path.join(pasta, "pedido.json")
                    if not os.path.exists(arq):
                        continue
                    try:
                        d = json.load(open(arq))
                    except Exception:
                        continue
                    if (d.get("estado") == "aguardando_comprovante"
                            or _video_pendente(d)):
                        try:
                            _vigiar_pedido(nome, pasta)
                        except Exception as e:
                            print("vigia: erro no pedido", nome, e, flush=True)
        except Exception as e:
            print("vigia: erro no ciclo", e, flush=True)
        time.sleep(60)

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def _ler_corpo(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(n) if n else b""
        texto = raw.decode("utf-8", "replace")
        print("WEBHOOK RECEBIDO", self.command, self.path,
              "tipo", self.headers.get("Content-Type"), "corpo", texto[:2000].replace("\n", " | "), flush=True)
        if not texto.strip():
            return {}
        try:
            return json.loads(texto)
        except Exception:
            qs = urllib.parse.parse_qs(texto)
            return {k: v[0] if len(v) == 1 else v for k, v in qs.items()}
    def do_POST(self):
        rota = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if rota == "/webhook-comprovante":
            # v18: fluxo de midia da ZapData avisa que chegou foto/documento
            # numa conversa -> a ponte confere o comprovante NA HORA.
            try:
                dados = self._ler_corpo()
            except Exception:
                dados = {}
            bruto = json.dumps(dados, ensure_ascii=False)
            tel_q = "".join(c for c in str((query.get("tel") or [""])[0]) if c.isdigit())
            tel = tel_q
            if not tel:
                for chave in ("telefone", "phone", "telefone_br", "numero"):
                    v = "".join(c for c in str(dados.get(chave) or "") if c.isdigit())
                    if len(v) >= 10:
                        tel = v
                        break
            if not tel:
                achou = re.findall(r"55\d{10,11}", bruto)
                tel = achou[0] if achou else ""
            cid_hook = None
            cont = dados.get("contact") or dados.get("contato") or {}
            if isinstance(cont, dict):
                cid_hook = cont.get("id") or cont.get("contact_id")
            cid_hook = cid_hook or dados.get("_contact_id") or dados.get("contact_id")
            print("webhook-pagamento: aviso recebido", tel, flush=True)
            if tel:
                threading.Thread(target=_webhook_pagamento_thread,
                                 args=(tel, cid_hook), daemon=True).start()
            return self._json(200, {"ok": True, "via": "webhook-pagamento"})
        if rota in ("/pedido", "/webhook", "/gerar-previa", "/gerar_previa", "/previa"):
            try:
                dados = self._ler_corpo()
                pedido = normalizar(dados, query)
                letra_up = str(pedido.get("letra") or "").upper()
                if "PACOTE" not in letra_up or "LETRA" not in letra_up:
                    # rota nova: webhook so com telefone -> ponte le a conversa
                    try:
                        if not montar_da_conversa(pedido):
                            return self._json(200, {"estado": "sem_ficha_na_conversa"})
                    except Exception as e:
                        print("erro montar_da_conversa", e, flush=True)
                        return self._json(200, {"estado": "erro_leitura_conversa", "erro": str(e)})
                tel = "".join(c for c in str(pedido.get("telefone") or pedido.get("phone") or "") if c.isdigit())
                chave_dup = hashlib.sha256((tel + "|" + str(pedido.get("letra") or "")).encode()).hexdigest()
                agora = time.time()
                with _lock:
                    ant = _recentes.get(chave_dup)
                    if ant and agora - ant[0] < 600 and str(pedido.get("letra") or "").strip():
                        base = f"https://{self.headers.get('Host')}"
                        print("pedido duplicado ignorado", ant[1], flush=True)
                        return self._json(200, {"id": ant[1], "estado": "duplicado",
                            "previa_url": f"{base}/previa/{ant[1]}.mp3",
                            "completa_url": f"{base}/completa/{ant[1]}.mp3"})
                pedido["base_url"] = f"https://{self.headers.get('Host')}"
                pid = uuid.uuid4().hex[:12]
                with _lock:
                    _recentes[chave_dup] = (agora, pid)
                def fundo():
                    try: processar(pedido, pid)
                    except Exception as e: print("erro pedido", pid, e, flush=True)
                threading.Thread(target=fundo, daemon=True).start()
                base = pedido["base_url"]
                self._json(200, {"id": pid, "estado": "gerando",
                                 "previa_url": f"{base}/previa/{pid}.mp3",
                                 "completa_url": f"{base}/completa/{pid}.mp3"})
            except Exception as e:
                print("erro webhook", e, flush=True)
                self._json(200, {"estado": "erro_dados", "erro": str(e)})
        elif rota == "/teste-audio":
            try:
                d = self._ler_corpo()
                tel = "".join(c for c in str(d.get("telefone", "")) if c.isdigit())
                if len(tel) <= 11: tel = "55" + tel
                iid, _ = descobrir_ids(d.get("conexao", "977192347"))
                _url_ta = str(d["url"] or "")
                _txt_ta = ("🎉✅ SUA MÚSICA FOI ENTREGUE! Essa é a sua música COMPLETA ❤️🎶"
                           if ("/completa" in _url_ta or "/versao" in _url_ta)
                           else "Sua prévia chegou! 🎶 Ouça os 30 segundos da sua música:")
                resp = mcp("tools/call", {"name": "zapdata_send_message", "arguments": {
                    "phone": tel, "channel_id": iid, "type": "audio",
                    "media_url": _url_ta,
                    "text": _txt_ta}})
                print("teste audio mcp", tel, json.dumps(resp)[:500], flush=True)
                self._json(200, resp)
            except Exception as e:
                self._json(500, {"erro": str(e)})
        elif rota == "/video-manual":
            try:
                corpo = self._ler_corpo() or {}
            except Exception:
                corpo = {}
            try:
                self._json(200, _video_manual(corpo))
            except Exception as e:
                self._json(500, {"erro": str(e)})
        elif rota.startswith("/fazer-video/"):
            try:
                corpo = self._ler_corpo() or {}
            except Exception:
                corpo = {}
            pid = rota.split("/")[2]
            pasta = os.path.join(PEDIDOS, pid)
            arq = os.path.join(pasta, "pedido.json")
            if not os.path.exists(arq):
                return self._json(404, {"erro": "pedido nao encontrado"})
            d = json.load(open(arq))
            if corpo.get("fotos"):
                d["video_fotos"] = int(corpo["fotos"])
                json.dump(d, open(arq, "w"), ensure_ascii=False)
            threading.Thread(target=_vigiar_video, args=(pid, pasta, d, True),
                             daemon=True).start()
            self._json(200, {"id": pid, "video_fotos": _video_fotos_pedido(d),
                             "disparado": True})
        elif rota.startswith("/pago/"):
            self._ler_corpo()
            pid = rota.split("/")[2]
            arq = os.path.join(PEDIDOS, pid, "pedido.json")
            if not os.path.exists(arq): return self._json(404, {"erro": "pedido não encontrado"})
            d = json.load(open(arq)); d["estado"] = "pago"
            json.dump(d, open(arq, "w"), ensure_ascii=False)
            base = f"https://{self.headers.get('Host')}"
            self._json(200, {"id": pid, "estado": "pago", "completa_url": f"{base}/completa/{pid}.mp3"})
        else:
            self._ler_corpo()
            print("rota desconhecida", rota, flush=True)
            self._json(404, {"erro": "rota desconhecida"})
    def do_GET(self):
        rota = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        if rota == "/":
            return self._json(200, {"ponte": "no ar", "versao": "26-12-wsanto-6-base-v38"})
        if rota == "/pedido-do-telefone":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            tel = (q.get("tel") or [""])[0]
            pid, d = _achar_pedido_do_telefone(tel)
            if not pid:
                return self._json(404, {"erro": "sem pedido pra esse telefone"})
            return self._json(200, {"pid": pid, "estado": d.get("estado"),
                                    "completa_entregue": bool(d.get("completa_entregue")),
                                    "video_entregue": bool(d.get("video_entregue")),
                                    "video_fotos": _video_fotos_pedido(d),
                                    "valor": d.get("valor"),
                                    "pacote": d.get("pacote")})
        if rota == "/alertas":
            try:
                reg = json.load(open(DESCOBERTA_ARQ)) if os.path.exists(DESCOBERTA_ARQ) else {}
            except Exception:
                reg = {}
            sem_letra = []
            if os.path.isdir(PEDIDOS):
                for nome in sorted(os.listdir(PEDIDOS)):
                    arq = os.path.join(PEDIDOS, nome, "pedido.json")
                    if not os.path.exists(arq):
                        continue
                    try:
                        dd = json.load(open(arq))
                    except Exception:
                        continue
                    if dd.get("estado") == "ficha_sem_letra":
                        sem_letra.append({"pid": nome, "telefone": dd.get("telefone"),
                                          "motivo": dd.get("motivo"),
                                          "desde": dd.get("previa_em")})
            return self._json(200, {"alertas": reg.get("alertas", []),
                                    "fichas_sem_letra": sem_letra})
        if rota == "/cota":
            est = _cota_estado()
            return self._json(200, {"dia": est.get("dia"), "limite_referencia": _COTA_LIMITE,
                                    "contagem": est.get("contagem", {}),
                                    "por_token": est.get("por_token", {}),
                                    "piscina": {"credenciais": len(_POOL),
                                                "idx_por_ferramenta": _pool_estado().get("idx", {})},
                                    "avisos_enviados": est.get("avisos", {})})
        if rota.startswith("/debug-conversa"):
            try:
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                tel = "".join(c for c in (q.get("tel") or [""])[0] if c.isdigit())
                _cid, msgs = _conversa_do_telefone(tel, "Music Studio")
                forma = []
                for i, m in enumerate(msgs):
                    t = str(m.get("texto") or "")
                    forma.append({"i": i, "de": m.get("de"), "tipo": m.get("tipo"),
                                  "chars": len(t), "linhas": t.count("\n") + 1 if t else 0,
                                  "inicio": t[:45].replace("\n", " ")})
                return self._json(200, {"telefone": tel, "total": len(msgs), "msgs": forma})
            except Exception as e:
                return self._json(500, {"erro": str(e)})
        if rota.startswith("/mcp-tools"):
            try:
                ini = mcp("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                         "clientInfo": {"name": "ponte-musica", "version": "1.0"}})
                tools = mcp("tools/list")
                return self._json(200, {"initialize": ini, "tools": tools})
            except Exception as e:
                return self._json(500, {"erro": str(e)})
        if rota.startswith("/teste-leitura"):
            try:
                return self._json(200, teste_leitura())
            except Exception as e:
                return self._json(500, {"erro": str(e)})
        if rota.startswith("/execucoes"):
            try:
                return self._json(200, zap("GET", "/v1/executions?limit=5"))
            except Exception as e:
                return self._json(500, {"erro": str(e)})
        partes = rota.strip("/").split("/")
        if len(partes) == 2 and partes[0] == "video":
            pid = partes[1].replace(".mp4", "")
            arq = os.path.join(PEDIDOS, pid, "pedido.json")
            ok_gate = False
            if os.path.exists(arq):
                dd = json.load(open(arq))
                ok_gate = bool(dd.get("video_entregue") or dd.get("estado") == "pago")
            if not ok_gate:
                return self._json(403, {"erro": "video so apos pagamento"})
            caminho = os.path.join(PEDIDOS, pid, "video.mp4")
            if os.path.exists(caminho):
                dados = open(caminho, "rb").read()
                self.send_response(200); self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(dados))); self.end_headers()
                self.wfile.write(dados); return
        if len(partes) == 2 and partes[0] in ("previa", "completa", "completa2",
                                              "versao1", "versao2", "versao3", "versao4"):
            pid = partes[1].replace(".mp3", "")
            if partes[0] in ("completa", "completa2", "versao1", "versao2", "versao3", "versao4"):
                arq = os.path.join(PEDIDOS, pid, "pedido.json")
                if not os.path.exists(arq) or json.load(open(arq)).get("estado") != "pago":
                    return self._json(403, {"erro": "completa só após pagamento"})
            caminho = os.path.join(PEDIDOS, pid, partes[0] + ".mp3")
            if os.path.exists(caminho):
                dados = open(caminho, "rb").read()
                self.send_response(200); self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Content-Length", str(len(dados))); self.end_headers()
                self.wfile.write(dados); return
        self._json(404, {"erro": "não encontrado"})
    def log_message(self, *a): pass

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "servir":
        porta = int(os.environ.get("PORT", sys.argv[2] if len(sys.argv) > 2 else 8765))
        class Servidor(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True
        servidor = Servidor(("0.0.0.0", porta), Handler)
        print(f"Ponte ouvindo na porta {servidor.server_address[1]}", flush=True)
        threading.Thread(target=vigia_comprovantes, daemon=True).start()
        servidor.serve_forever()
    else:
        print(json.dumps(processar({
            "telefone": "simulado", "titulo": "Teste Ponte",
            "estilo": "Arrocha, Brazilian romantic arrocha, male vocal", "voz": "m",
            "letra": "[Verso]\nHoje eu quero te dizer\nQue meu coração é seu\n[Refrão]\nFica comigo, meu amor\nFica comigo, por favor"}), ensure_ascii=False))
