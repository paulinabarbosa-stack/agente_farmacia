"""Catalogo real da Drogaria Saude e Vida para a Isabela.

Busca em `produtos` + `estoque` (Supabase) o que o cliente pediu e devolve um
texto para ser colocado no contexto da IA. So lista produtos COM estoque.
Se der qualquer erro, devolve "" e a Isabela segue como antes (tabela fixa).
"""
import os
import re
import threading
import unicodedata
import requests

SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY")

MAX_PRODUTOS = 30

PALAVRAS_IGNORADAS = {
    "querer", "quiser", "queira", "vamos", "podemos", "podem", "separa", "separar", "coloca", "colocar",
    "bota", "botar", "mande", "levo", "levarei", "ficar", "fico", "ajuda", "ajudar", "saber", "falar",
    "duas", "tres", "quatro", "cinco", "seis", "sete", "oito", "nove", "dez", "onze", "doze",
    "meia", "duzia", "pacote", "pacotes", "frasco", "frascos", "tubo", "tubos", "blister", "cartelas",
    "preciso", "precisamos", "queremos", "necessito", "levar", "pegar", "adicionar", "incluir", "tambem",
    "tem", "tenho", "temos", "quero", "queria", "gostaria", "preciso", "precisa", "voces",
    "vcs", "para", "pra", "uma", "umas", "uns", "com", "sem", "por", "favor", "pode",
    "poderia", "verificar", "verifica", "valor", "preco", "quanto", "custa", "fica",
    "sobre", "esse", "essa", "esse", "aqui", "ola", "oi", "bom", "boa", "dia", "tarde",
    "noite", "obrigado", "obrigada", "sim", "nao", "isso", "isto", "outro", "outra",
    "voce", "vc", "senhora", "senhor", "mais", "menos", "estoque", "disponivel", "remedio", "medicamento", "comprar",
    "compra", "pedido", "pagamento", "pix", "cartao", "dinheiro", "entrega", "entregar",
    "retirar", "buscar", "endereco", "cpf", "nome", "cidade", "rua", "numero", "casa",
    "ficou", "total", "frete", "taxa", "caixa", "caixas", "cartela", "unidade",
    "unidades", "comprimido", "comprimidos", "capsula", "capsulas", "ainda", "tambem",
    "quais", "qual", "como", "esta", "estao", "vai", "vou", "muito", "tudo", "certo",
    "claro", "ok", "blz", "beleza", "obg", "vlw", "valeu", "agora", "hoje", "amanha",
    "preciso", "gostei", "tamanho", "tamanhos", "medicamentos", "produto", "produtos", "itens", "item", "dois", "tres", "quatro", "cinco", "pedir", "pedido", "somente", "apenas", "teria", "seria", "queria", "quer", "ser", "tinha", "coisas", "coisa", "cois", "negocio", "negocios", "trem", "bagulho", "existe", "haveria", "entao", "mesmo", "so", "porem", "mas", "tambem", "talvez", "acho", "pois", "devia", "deveria", "laboratorio", "lab", "marca", "generico", "similar", "referencia", "opcao", "opcoes", "outras", "gostaria", "alguma", "algum", "aquele", "aquela", "mesmo", "mesma", "pegar", "levar", "leva", "manda", "mandar", "envia", "enviar",
}


def _sem_acento(texto):
    return "".join(
        c for c in unicodedata.normalize("NFD", texto or "") if unicodedata.category(c) != "Mn"
    ).lower()


def _padrao(token):
    # Palavras curtas (ate 5 letras) ficam exatas: "tira" virando "t_r_" achava PROCTER, NATURA...
    # So a vogal inicial vira coringa (acento: "oleo" -> "_leo" acha "OLEO" e "OLEO").
    if len(token) <= 5:
        return ("_" + token[1:]) if token and token[0] in "aeiou" else token
    # palavras longas: vogais viram '_' (coringa) para achar com ou sem acento no catalogo
    return "".join("_" if c in "aeiou" else c for c in token)


def _tokens(texto):
    t = _sem_acento(texto)
    # "40 mg" / "40 Mg" -> "40mg"
    t = re.sub(r"(\d)\s*(mg|mcg|ml|ui|g)\b", r"\1\2", t)
    achados = re.findall(r"[a-z0-9]+", t)
    saida = []
    for p in achados:
        if p in PALAVRAS_IGNORADAS:
            continue
        # dosagens (500mg, 40mg, 10ml) valem; palavras curtas nao
        if re.fullmatch(r"\d+(mg|g|ml|mcg|ui)", p) or len(p) >= 4:
            if p not in saida:
                saida.append(p)
    return saida


class CatalogoIndisponivel(Exception):
    """Banco/estoque fora do ar: NAO pode virar 'produto nao encontrado'."""


def _headers():
    return {"apikey": SUPABASE_ANON_KEY, "Authorization": f"Bearer {SUPABASE_ANON_KEY}"}


SINONIMOS = {
    "fralda": ["fralda", "frd"],
    "fraldas": ["fralda", "frd"],
    "absorvente": ["absorvente", "abs"],
    "shampoo": ["shampoo", "xampu", "sh "],
    "condicionador": ["condicionador", "cond"],
    "protetor": ["protetor", "prot"],
    "comprimido": ["comprimido", "cpr", "comp"],
    "xarope": ["xarope", "xpe", "sol", "susp"],
    "gotas": ["gotas", "gts"],
    "solucao": ["solucao", "sol"],
    "suspensao": ["suspensao", "susp"],
    "pomada": ["pomada", "pom"],
    "creme": ["creme", "cr"],
    "colirio": ["colirio", "col"],
    "efervescente": ["efervescente", "efev", "efer"],
    "injetavel": ["injetavel", "inj"],
    "espinha": ["espinha", "acne"],
    "espinhas": ["espinha", "acne"],
    "acne": ["espinha", "acne"],
    "acnes": ["espinha", "acne"],
}


def _filtro_token(t):
    # procura no nome (que o HOS corta em 25 letras, ex.: "...40M") e tambem na
    # descricao completa guardada na sincronizacao (ex.: "...40MG C/30CPR REV")
    var = list(SINONIMOS.get(t, [t]))
    # "purant4" (junto) tambem acha "PURAN T4" (com espaco no cadastro)
    if re.fullmatch(r"[a-z]{4,}\d{1,3}", t):
        letras = re.match(r"[a-z]+", t).group(0)
        numeros = t[len(letras):]
        for corte in (1, 2, 3):
            if len(letras) - corte >= 3:
                var.append(f"{letras[:-corte]} {letras[-corte:]}{numeros}")
    partes = []
    for v in var:
        p = _padrao(v)
        partes.append(f"nome.ilike.*{p}*")
        partes.append(f"descricao_completa.ilike.*{p}*")
    return "or(" + ",".join(partes) + ")"


def _buscar_produtos(tokens):
    """Produtos cujo nome contem TODAS as palavras (ate 4)."""
    usados = list(tokens)[:4]
    if not usados:
        return []
    filtros = ",".join(_filtro_token(t) for t in usados)
    url = f"{SUPABASE_URL}/rest/v1/produtos"
    base = {"and": f"({filtros})", "order": "nome", "limit": 120}
    # ctrl = flag "Controlado" que o HOS informa no cadastro (guardado em hos_raw)
    r = requests.get(
        url, headers=_headers(), timeout=15,
        params={**base, "select": "id,nome,preco,preco_venda,descricao_completa,ctrl:hos_raw->>Controlado"},
    )
    if not r.ok:
        # se o campo extra falhar, busca sem ele (a busca nunca pode parar)
        r = requests.get(
            url, headers=_headers(), timeout=15,
            params={**base, "select": "id,nome,preco,preco_venda,descricao_completa"},
        )
    if not r.ok:
        print(f"[CATALOGO] erro produtos: {r.status_code} {r.text[:150]}")
        raise CatalogoIndisponivel(f"produtos {r.status_code}")
    return r.json()


def _com_estoque(produtos):
    if not produtos:
        return []
    lojas = {}
    # em lotes, para a URL nao ficar grande demais
    for ini in range(0, len(produtos), 40):
        lote = produtos[ini:ini + 40]
        ids = ",".join(p["id"] for p in lote)
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/estoque",
            headers=_headers(),
            params={
                "produto_id": f"in.({ids})",
                "quantidade": "gt.0",
                "select": "produto_id,quantidade,unidades(nome)",
                "limit": 1000,
            },
            timeout=15,
        )
        if not r.ok:
            print(f"[CATALOGO] erro estoque: {r.status_code} {r.text[:150]}")
            raise CatalogoIndisponivel(f"estoque {r.status_code}")
        for e in r.json():
            nome_loja = (e.get("unidades") or {}).get("nome") or "loja"
            lojas.setdefault(e["produto_id"], []).append(nome_loja)
    resultado = []
    for p in produtos:
        if p["id"] in lojas:
            resultado.append({**p, "lojas": sorted(set(lojas[p["id"]]))})
    return resultado


ERROS_COMUNS = {
    "flauda": "fralda", "fralsa": "fralda", "frauda": "fralda", "fraldas": "fralda",
    "dipiron": "dipirona", "dipirina": "dipirona", "paracetamo": "paracetamol",
    "atorvastatina": "atorvastatina", "atorvastatia": "atorvastatina",
}


def _corrigir(tokens):
    return [ERROS_COMUNS.get(t, t) for t in tokens]


_VOCAB = {"quando": 0.0, "palavras": []}
_VOCAB_LOCK = threading.Lock()


def _vocabulario():
    """Palavras do catalogo (nome + descricao), sem acento e minusculas. Cache de 6 h."""
    import time
    agora = time.time()
    if _VOCAB["palavras"] and agora - _VOCAB["quando"] < 21600:
        return _VOCAB["palavras"]
    with _VOCAB_LOCK:
        if _VOCAB["palavras"] and time.time() - _VOCAB["quando"] < 21600:
            return _VOCAB["palavras"]
        palavras = set()
        ini = 0
        try:
            while ini < 40000:
                r = requests.get(
                    f"{SUPABASE_URL}/rest/v1/produtos",
                    headers={**_headers(), "Range": f"{ini}-{ini + 999}"},
                    params={"select": "nome,descricao_completa", "order": "id"},
                    timeout=20,
                )
                if not r.ok:
                    print(f"[CATALOGO] vocabulario: {r.status_code} {r.text[:100]}")
                    break
                linhas = r.json()
                for l in linhas:
                    txt = _sem_acento(f"{l.get('nome') or ''} {l.get('descricao_completa') or ''}")
                    for w in re.findall(r"[a-z]{5,}", txt):
                        palavras.add(w)
                if len(linhas) < 1000:
                    break
                ini += 1000
        except Exception as e:
            print("[CATALOGO] erro vocabulario:", e)
        if palavras:
            _VOCAB["palavras"] = sorted(palavras)
            _VOCAB["quando"] = time.time()
            print(f"[CATALOGO] vocabulario carregado: {len(palavras)} palavras")
    return _VOCAB["palavras"]


def _corrigir_digitacao(tokens):
    """Corrige erro de digitacao pelo vocabulario do catalogo (ex.: rosuvastativa -> rosuvastatina).
    So mexe em palavras de 6+ letras que nao existem no catalogo."""
    import difflib
    vocab = _vocabulario()
    if not vocab:
        return tokens
    conjunto = set(vocab)
    saida = []
    for t in tokens:
        if len(t) < 6 or not t.isalpha() or t in conjunto:
            saida.append(t)
            continue
        candidatas = [w for w in vocab if abs(len(w) - len(t)) <= 2 and w[0] == t[0]]
        p = difflib.get_close_matches(t, candidatas, n=1, cutoff=0.85)
        saida.append(p[0] if p else t)
    return saida


try:  # aquece o vocabulario em segundo plano para a 1a consulta nao esperar
    if SUPABASE_URL and SUPABASE_ANON_KEY:
        threading.Thread(target=_vocabulario, daemon=True).start()
except Exception:
    pass


def _procurar(tokens, _corrigido=False):
    achados, usados, soltou = _procurar_base(tokens)
    if not achados and not _corrigido:
        corrigidos = _corrigir_digitacao(_corrigir(tokens)[:4])
        if corrigidos != _corrigir(tokens)[:4]:
            print(f"[CATALOGO] digitacao corrigida: {tokens} -> {corrigidos}")
            return _procurar(corrigidos, _corrigido=True)
    return achados, usados, soltou


def _procurar_base(tokens):
    """Procura produtos COM estoque. Devolve (achados, palavras_usadas, soltou_do_fim).
    Tenta com todas as palavras; se nao achar, solta as do final (marca,
    tamanho, dosagem). Se nada, tenta sem a 1a palavra (palavra solta no
    inicio, ex.: 'vou querer ...'). So conta como PARCIAL quando soltou
    palavras do FINAL."""
    tokens = _corrigir(tokens)[:4]
    if not tokens:
        return [], [], False
    # Se o pedido tem 2+ palavras e a busca com todas nao acha nada, uma palavra rara
    # sozinha (ex.: 'espinha' em 'adesivo para espinha') pode achar o produto certo,
    # enquanto a palavra comum ('adesivo') traria itens sem relacao.
    if len(tokens) >= 2 and not _com_estoque(_buscar_produtos(tokens)):
        melhor = None
        for t in tokens:
            if re.fullmatch(r"\d+(mg|g|ml|mcg|ui)", t):
                continue
            # so palavras do dicionario (ex.: espinha/acne). Marca solta (ex.: "gtech") NAO pode
            # puxar um produto de outra categoria (aparelho de pressao no lugar de tira de glicose).
            if t not in SINONIMOS:
                continue
            achados_t = _com_estoque(_buscar_produtos([t]))
            if achados_t and len(achados_t) <= 6:
                if melhor is None or len(achados_t) < len(melhor[0]):
                    melhor = (achados_t, [t])
        if melhor:
            return melhor[0], melhor[1], True
    def so_dose(lista):
        # so dosagens (15mg, 500mg...) = nao e nome de produto
        return all(re.fullmatch(r"\d+(mg|g|ml|mcg|ui)", t) for t in lista)

    for ini in range(min(2, len(tokens))):
        resto = tokens[ini:]
        for k in range(len(resto), 0, -1):
            # nunca procurar so pela dose: traria remedios sem relacao com o pedido
            if so_dose(resto[:k]):
                continue
            achados = _com_estoque(_buscar_produtos(resto[:k]))
            if achados:
                return achados, resto[:k], k < len(resto)
    return [], [], False


def _segmentos(texto):
    """Divide a mensagem em pedaços, um por produto pedido
    (ex.: '3 dipirona e 2 atorvastatina. e 1 fralda personal')."""
    texto = re.sub(r"(\d),(\d)", r"\1.\2", texto or "")
    partes = re.split(r"[.;\n,]| e | mais | alem d[eo] | tambem ", " " + texto + " ", flags=re.I)
    saida = []
    for p in partes:
        tk = _tokens(p)
        if tk:
            saida.append(tk)
    return saida[:4]


def _nome_para_exibir(p):
    """Junta o nome (que o HOS corta em 25 letras, ex.: 'ATORVASTATINA CALCICA 40M')
    com a descricao (ex.: '40MG C/30CPR REV CIMED') sem repetir pedacos."""
    nome = (p.get("nome") or "").strip()
    desc = (p.get("descricao_completa") or "").strip()
    if not desc:
        return nome
    nl, dl = nome.lower(), desc.lower()
    if dl in nl:
        return nome
    if nl in dl:
        return desc
    palavras = nome.split()
    dw = dl.split()
    pn = {w for w in nl.split() if w.isalnum() or len(w) > 1}
    if pn and pn <= set(dw):
        return desc
    if palavras and dw:
        ultima = palavras[-1].lower()
        # ultimo pedaco do nome e so o comeco (cortado) da 1a palavra da descricao
        if len(ultima) >= 2:
            dwords = desc.split()
            for i, w in enumerate(dwords):
                if w.lower().startswith(ultima):
                    antes = dwords[:i]
                    marca = f"({' '.join(antes)})" if antes else ""
                    return " ".join(palavras[:-1] + ([marca] if marca else []) + dwords[i:]).strip()
    # nome e descricao se completam (ex.: 'ETODOLACO' + '500MG C/14 REV ALTHAIA'):
    # junta o nome com o que a descricao tem de novo
    ja = {w.lower() for w in palavras}
    resto = [w for w in desc.split() if w.lower() not in ja]
    if resto:
        return (nome + " " + " ".join(resto)).strip()
    return nome


_MARCAS_CACHE = {"quando": 0.0, "dados": {}}


def _marcas():
    """marca (minuscula, sem acento) -> (principio_ativo, controlado). Cache de 10 min."""
    import time
    agora = time.time()
    if agora - _MARCAS_CACHE["quando"] < 600 and _MARCAS_CACHE["quando"]:
        return _MARCAS_CACHE["dados"]
    dados = {}
    ok_marcas = False
    try:
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/marcas_equivalentes",
            headers=_headers(),
            params={"select": "marca,principio_ativo,controlado", "limit": 2000},
            timeout=10,
        )
        if r.ok:
            ok_marcas = True
            for m in r.json():
                dados[_sem_acento(m["marca"]).strip()] = (
                    _sem_acento(m["principio_ativo"]).strip(), bool(m.get("controlado"))
                )
        else:
            print(f"[CATALOGO] marcas_equivalentes: {r.status_code} {r.text[:120]}")
    except Exception as e:
        print("[CATALOGO] erro marcas:", e)
    if ok_marcas:  # so guarda no cache se a consulta deu certo (senao tenta de novo na proxima)
        _MARCAS_CACHE["quando"] = agora
        _MARCAS_CACHE["dados"] = dados
    return dados


def _equivalentes_da_marca(tk):
    """Se o cliente pediu uma MARCA conhecida (ex.: vurtuoso), procura itens do mesmo
    principio ativo. Devolve (marca, principio, controlado, achados) ou None."""
    marcas = _marcas()
    if not marcas:
        return None
    import difflib
    for t in tk:
        chave = t if t in marcas else None
        if not chave and len(t) >= 5 and not re.search(r"\d", t):
            # erro de digitacao: 'vurtuiso' ~ 'vurtuoso'
            parecidas = difflib.get_close_matches(t, list(marcas.keys()), n=1, cutoff=0.8)
            if parecidas:
                chave = parecidas[0]
        if chave:
            principio, controlado = marcas[chave]
            t = chave
            doses = [x for x in tk if re.fullmatch(r"\d+(mg|g|ml|mcg|ui)", x)]
            achados = _com_estoque(_buscar_produtos([principio] + doses)) if doses else []
            if not achados:
                achados = _com_estoque(_buscar_produtos([principio]))
            return t, principio, controlado, achados
    # cliente falou o nome GENERICO de um controlado (ex.: 'clonazepam')
    ativos_controlados = {p for (p, c) in marcas.values() if c}
    for t in tk:
        if t in ativos_controlados:
            return t, t, True, []
    return None


def _preco_do_item(p):
    try:
        return float(p.get("preco_venda") or p.get("preco") or 0)
    except Exception:
        return 0.0


_ANTIBIOTICOS = (
    "amoxicilina", "azitromicina", "cefalexina", "cefadroxila", "cefuroxima", "ceftriaxona",
    "ciprofloxacino", "levofloxacino", "norfloxacino", "claritromicina", "eritromicina",
    "sulfametoxazol", "metronidazol", "clindamicina", "doxiciclina", "tetraciclina",
    "penicilina", "ampicilina", "benzilpenicilina", "nitrofurantoina", "gentamicina",
    "cefaclor", "amoxil", "zitromax", "keflex", "bactrim", "flagyl",
)


def _exige_receita(p):
    """True so quando o dado diz: flag Controlado do HOS ou antibiotico da lista."""
    if str(p.get("ctrl") or "").strip().lower() == "true":
        return True
    txt = _sem_acento(f"{p.get('nome') or ''} {p.get('descricao_completa') or ''}")
    return any(a in txt for a in _ANTIBIOTICOS)


# reserva, caso a tabela marcas_equivalentes nao responda
_CONTROLADOS_BASE = (
    "clonazepam", "alprazolam", "escitalopram", "sertralina", "ritalina", "venvanse", "concerta",
)


def nome_exige_receita(nome):
    """True se o NOME ja diz que exige receita: antibiotico, ou marca/principio ativo
    controlado da tabela marcas_equivalentes. Usado no fechamento da venda."""
    txt = _sem_acento(nome or "")
    if any(a in txt for a in _ANTIBIOTICOS + _CONTROLADOS_BASE):
        return True
    for marca, (principio, controlado) in _marcas().items():
        if not controlado:
            continue
        for termo in (marca, principio):
            if len(termo) >= 4 and re.search(rf"\b{re.escape(termo)}\b", txt):
                return True
    return False


def produto_controlado_no_hos(produto_id):
    """True se o HOS marcou o produto como Controlado."""
    try:
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/produtos",
            headers=_headers(),
            params={"id": f"eq.{produto_id}", "select": "ctrl:hos_raw->>Controlado", "limit": 1},
            timeout=10,
        )
        if not r.ok:
            print(f"[CATALOGO] erro ao ver controlado: {r.status_code} {r.text[:120]}")
            return False
        linhas = r.json()
        return bool(linhas) and str(linhas[0].get("ctrl") or "").strip().lower() == "true"
    except Exception as e:
        print("[CATALOGO] erro ao ver controlado:", e)
        return False


def _linhas(achados, limite):
    linhas = []
    # Ordena do MAIS BARATO para o mais caro (itens sem preco vao para o fim).
    # Assim, quando o cliente pede pelo nome generico, as primeiras opcoes mostradas
    # sao as mais em conta e nao as caixas grandes / marcas de referencia.
    achados = sorted(achados, key=lambda p: (_preco_do_item(p) <= 0, _preco_do_item(p)))
    for p in achados[:limite]:
        # preco_venda = menor preco praticado (promocao/desconto); cai para o preco de lista
        preco = float(p.get("preco_venda") or p.get("preco") or 0)
        nome_exibido = _nome_para_exibir(p)
        marca_rx = " | [EXIGE RECEITA]" if _exige_receita(p) else ""
        linhas.append(f"  - {nome_exibido} | R$ {preco:.2f} | lojas: {', '.join(p['lojas'])}{marca_rx}")
    if len(achados) > limite:
        linhas.append(f"  (+ {len(achados) - limite} outros itens parecidos nao listados)")
    return linhas


REGRAS = (
    "REGRAS DESTE CATALOGO: (1) Use somente nome, dosagem e preco EXATAMENTE como listados; "
    "nunca invente nem troque dosagem, apresentacao ou marca. "
    "(2) Cada linha e uma apresentacao diferente (marca, quantidade de comprimidos). Se houver varias "
    "opcoes, mostre cada uma com o nome completo e o preco dela, SEM inventar faixa de preco; se forem "
    "muitas, mostre as principais e pergunte qual o cliente prefere. Liste TODAS as dosagens diferentes "
    "(ex.: 10mg, 20mg, 40mg, 80mg), nao so as primeiras. "
    "(3) Se a dosagem ou o tipo muda o produto e o cliente nao disse, pergunte antes de fechar. "
    "(4) Nao diga a loja ao cliente a menos que ele pergunte. "
    "(5) Receita medica: mencione receita SOMENTE se a linha do produto que o cliente escolheu tiver a marca [EXIGE RECEITA]; "
    "nesse caso avise que e necessario apresentar receita medica valida. Se a linha NAO tiver essa marca, NAO mencione receita, "
    "NAO diga que e controlado e NAO tente adivinhar (antigripais, analgesicos, vitaminas etc. nunca sao controlados). "
    "A marca [EXIGE RECEITA] e interna: nao escreva esse texto ao cliente. "
    "(6) Itens marcados como ENCONTRADO ou PARCIAL neste catalogo existem: NAO diga que nao temos e NAO use "
    "TRANSFERIR_ENCOMENDA para eles. "
    "(7) A tabela fixa de precos do roteiro tem valores ESTIMADOS e NAO vale mais para os produtos "
    "pedidos nesta mensagem: use SOMENTE os precos deste catalogo. Itens marcados NAO ENCONTRADO: mesmo que "
    "aparecam na tabela fixa, siga a regra de ENCOMENDA (pergunte o nome se ainda nao souber, depois "
    "TRANSFERIR_ENCOMENDA), mas SO depois de responder o que for possivel dos outros itens do pedido. "
    "(9) Se o cliente pediu uma dosagem, tamanho ou apresentacao (ex.: 40mg, tamanho G) e NENHUM item "
    "listado tem exatamente isso, diga com clareza que essa opcao nao esta disponivel e mostre o que ha, "
    "sem fingir que e a mesma coisa. "
    "(10) NUNCA informe um preco que nao esteja escrito neste catalogo. Se um item for NAO ENCONTRADO, nao "
    "cite preco dele, nao use precos de memoria, da tabela fixa ou de mensagens antigas desta conversa. "
    "Ao confirmar um pedido, use o nome completo e o preco exatos de uma linha deste catalogo. "
    "(11) Se o cliente citou so o TIPO de produto (ex.: 'fralda', 'shampoo', 'protetor') e a lista tem "
    "varios itens diferentes (marcas, tamanhos, quantidades), NAO escolha por ele: mostre ate 5 opcoes "
    "(nome completo e preco) e pergunte qual prefere (marca/tamanho). So feche com o item que ele "
    "escolher. "
    "(12) Quando houver mais de um item parecido, sempre diga a MARCA de cada um (esta no final do nome, "
    "ex.: BIO, MEDLEY, CIMED) e nunca diga que 'tanto faz'. "
    "(13) FINALIDADE: se o cliente disse para que quer o produto (ex.: 'adesivo para espinha', 'pomada para "
    "assadura', 'remedio para tosse') e o NOME dos itens listados nao mostra claramente que servem para essa "
    "finalidade, NAO ofereca esses itens: eles so combinaram numa palavra solta (ex.: 'adesivo'). Trate como "
    "NAO ENCONTRADO e siga a regra de encomenda. Nunca explique para que serve um produto alem do que esta "
    "escrito no proprio nome; se o cliente perguntar para que serve e o nome nao diz, encaminhe ao farmaceutico. "
    "(14) COPIE o nome de cada produto EXATAMENTE como esta na linha do catalogo, do comeco ao fim, incluindo "
    "o LABORATORIO/MARCA que fica no final (ex.: '... C/30CPR REV CIMED'). Nao encurte, nao corte palavras, "
    "nao troque acentos nem reescreva o nome. "
    "(15) Se o cliente perguntou so por um LABORATORIO ou MARCA (ex.: 'do laboratorio X tem?') sem dizer qual "
    "remedio, e a lista mistura produtos diferentes, NAO despeje a lista: pergunte qual remedio ou principio "
    "ativo ele procura desse laboratorio. Se ele ja falou de um remedio antes na conversa, confira so esse. "
    "(16) As linhas de cada item ja vem em ORDEM DE PRECO, da mais barata para a mais cara. Quando o cliente "
    "pediu pelo nome do principio ativo (ex.: 'anlodipino 5mg'), sem citar marca, mostre PRIMEIRO as opcoes "
    "mais em conta (ate 5, na ordem em que estao) e nao pule as baratas para mostrar as caras. Se houver itens "
    "MUITO mais caros que os primeiros (ex.: caixa maior ou marca de referencia), nao os liste de cara: diga em "
    "uma frase que ha outras marcas/apresentacoes mais caras e ofereca mostrar se o cliente quiser. Se o cliente "
    "pediu uma marca ou apresentacao especifica, mostre exatamente essa. "
    "(17) TIRAS DE GLICEMIA / GLICOSE: so funcionam no aparelho (glicosimetro) da MESMA marca. Se o cliente pediu "
    "uma marca/aparelho (ex.: G-Tech, Accu-Chek, OneTouch) que nao esta no estoque, NAO ofereca tiras de outra marca "
    "como se fossem alternativa: diga que as tiras de outra marca nao servem no aparelho dele, e que as unicas "
    "disponiveis sao para aparelhos dessa outra marca (cite qual) e pergunte qual aparelho ele tem. "
    "(18) Se o cliente pediu uma dose em MG (ex.: 75mg) e os itens listados sao em MCG (microgramas) do mesmo "
    "remedio (ex.: 75mcg), diga em uma frase que nao existe 75mg e que a apresentacao disponivel e em mcg "
    "(microgramas), e pergunte qual dose ele quer; NUNCA escolha a dose por ele. "
    "(19) CATEGORIA: NUNCA ofereca um produto de OUTRA CATEGORIA so porque combina numa palavra ou marca "
    "(ex.: aparelho de pressao G-Tech no lugar de tira de glicose; lamina de barbear no lugar de tira). Se o cliente "
    "citou uma marca como parte do pedido (ex.: 'tira de glicose, G-Tech Free'), a marca e do MESMO produto, nao "
    "um segundo pedido. Quando o que existe no catalogo e de outra categoria, trate como NAO ENCONTRADO. "
    "(8) NUNCA diga 'so um instante', 'ja volto', 'vou buscar o preco' ou 'vou verificar e retorno': voce "
    "nao consegue voltar depois. Responda tudo o que sabe AGORA, na mesma mensagem, e peca so o que "
    "realmente falta ao cliente."
)


def _eh_laboratorio(token):
    """True se alguma linha do catalogo tem esse laboratorio (fabricante)."""
    if len(token) < 3:
        return False
    try:
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/produtos",
            headers=_headers(),
            params={"fabricante": f"ilike.*{token}*", "select": "id", "limit": 1},
            timeout=10,
        )
        return bool(r.ok and r.json())
    except Exception:
        return False


def _marca_conhecida(token):
    """Devolve (principio_ativo, controlado) se o token e uma marca da tabela (aceita erro de digitacao)."""
    import difflib
    marcas = _marcas()
    if token in marcas:
        return marcas[token]
    if len(token) >= 5 and not re.search(r"\d", token):
        p = difflib.get_close_matches(token, list(marcas.keys()), n=1, cutoff=0.8)
        if p:
            return marcas[p[0]]
    return None


PALAVRAS_DE_LABORATORIO = {"marca", "laboratorio", "fabricante", "lab", "marcas"}


def _so_laboratorio(texto_atual, textos_anteriores, limite):
    """Se a mensagem e SO um laboratorio (ex.: 'da marca althaia?'), responde usando o
    remedio da conversa anterior. Devolve o texto do bloco ou None."""
    tk = [t for t in _tokens(texto_atual) if t not in PALAVRAS_DE_LABORATORIO]
    if not tk or len(tk) > 2:
        return None
    labs = [t for t in tk if _eh_laboratorio(t)]
    if len(labs) != len(tk):
        return None
    # se a palavra tambem e nome de produto (ex.: "puran"), nao e so laboratorio
    try:
        if any(_buscar_produtos([t]) for t in labs):
            return None
    except CatalogoIndisponivel:
        return None
    lab = labs[0]
    anterior = []
    for t in reversed((textos_anteriores or [])[-3:]):
        cand = [x for x in _tokens(t) if x not in PALAVRAS_DE_LABORATORIO and x != lab and not _eh_laboratorio(x)]
        if cand:
            anterior = cand
            break
    if not anterior:
        return (
            f"LABORATORIO SEM REMEDIO - o cliente perguntou so pelo laboratorio \"{lab}\" sem dizer qual remedio. "
            f"NAO liste produtos desse laboratorio: pergunte qual remedio ou principio ativo ele procura."
        )
    produto = []
    for x in anterior[:3]:
        info = _marca_conhecida(x)
        produto.append(info[0] if info else x)
    achados = _com_estoque(_buscar_produtos(produto + [lab]))
    pedido = " ".join(produto)
    if achados:
        return (
            f"ENCONTRADO - cliente pediu: \"{pedido}\" do laboratorio {lab} -> {len(achados)} item(ns) com estoque:\n"
            + "\n".join(_linhas(achados, limite))
        )
    return (
        f"NAO ENCONTRADO NO ESTOQUE - cliente pediu \"{pedido}\" do laboratorio {lab}: esse laboratorio NAO tem "
        f"esse produto em estoque. Diga isso com clareza e NAO liste outros produtos do laboratorio."
    )


_ORDINAIS = {"primeiro": 1, "primeira": 1, "segundo": 2, "segunda": 2, "terceiro": 3, "terceira": 3,
             "quarto": 4, "quarta": 4, "quinto": 5, "quinta": 5}


def _escolha_numerica(texto):
    """Se a mensagem e SO a escolha de uma opcao ('2', 'o 2', 'pode ser o 2', 'a segunda'),
    devolve o numero; senao None."""
    t = _sem_acento(texto or "").strip().lower()
    t = re.sub(r"[.!?,;:]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"\b(por favor|pf|pfv|obrigad[oa]|ok|entao|ai|ta|ta bom)\b", " ", t)
    t = re.sub(r"\b(pode ser|quero|vou querer|vou levar|me ve|manda|seria|fica com|vai ser|prefiro|escolho)\b", " ", t)
    t = re.sub(r"\b(o|a|os|as|de|da|do|opcao|numero|n|item|numero)\b", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    if re.fullmatch(r"\d{1,2}", t):
        return int(t)
    if t in _ORDINAIS:
        return _ORDINAIS[t]
    return None


def _doses(texto):
    t = _sem_acento(texto).replace(",", ".")
    return set(re.findall(r"\d+(?:\.\d+)?(?:mg|mcg|ml|ui|g)\b", re.sub(r"(\d)\s+(mg|mcg|ml|ui|g)\b", r"\1\2", t)))


def conferir_item_do_pedido(nome, preco):
    """Confere um item antes de fechar a venda. Devolve (produto, opcoes):
    produto = item do estoque com o mesmo nome, dosagem e preco; se nao houver um unico
    certo, produto = None e opcoes = ate 5 itens parecidos para o cliente escolher.
    preco None = preco negociado com atendente, nao confere o valor."""
    palavras = [t for t in _tokens(nome or "") if not re.search(r"\d", t)]
    if not palavras:
        return None, []
    candidatos = {p["id"]: p for p in _com_estoque(_buscar_produtos(palavras[:1]))}
    if len(palavras) > 1:
        candidatos.update({p["id"]: p for p in _com_estoque(_buscar_produtos(palavras[:2]))})
    opcoes = sorted(candidatos.values(), key=lambda p: (_preco_do_item(p) <= 0, _preco_do_item(p)))[:5]
    if not candidatos:
        return None, []

    doses = _doses(nome)
    pedidas = set(re.findall(r"[a-z0-9]+", _sem_acento(nome)))
    certos = []
    for p in candidatos.values():
        exibido = _nome_para_exibir(p)
        if not doses <= _doses(exibido):
            continue
        if preco is not None and abs(_preco_do_item(p) - (_num_preco(preco) or 0)) > 0.011:
            continue
        do_produto = set(re.findall(r"[a-z0-9]+", _sem_acento(exibido)))
        certos.append((len(pedidas & do_produto), -len(do_produto - pedidas), p))
    if not certos:
        return None, opcoes
    certos.sort(key=lambda x: (x[0], x[1]), reverse=True)
    if len(certos) > 1 and certos[0][0] == certos[1][0]:
        # mais de um serve igualmente (ex.: sem dizer o laboratorio): o cliente escolhe
        if pedidas != set(re.findall(r"[a-z0-9]+", _sem_acento(_nome_para_exibir(certos[0][2])))):
            return None, [x[2] for x in certos][:5]
    return certos[0][2], []


def _num_preco(valor):
    try:
        return float(str(valor).replace("R$", "").replace(",", ".").strip())
    except Exception:
        return None


def _escolha_com_pergunta(texto):
    """'1 e tem amoxicilina?' -> (1, 'tem amoxicilina?'): escolha da lista anterior MAIS um
    pedido novo. '2 dipirona' ou '1 caixa' NAO entram aqui (numero = quantidade)."""
    m = re.match(
        r"\s*(?:quero |pode ser |vou querer |vou levar )?(?:o |a )?(?:opcao |opção |numero |número |item )?"
        r"(\d{1,2}|primeir[oa]|segund[oa]|terceir[oa]|quart[oa]|quint[oa])\s*"
        r"(?:,\s*e\s|,\s|\.\s|\se\s|\n)\s*(.+)",
        texto or "", flags=re.I | re.S,
    )
    if not m:
        return None
    bruto, resto = m.group(1).lower(), m.group(2).strip()
    numero = int(bruto) if bruto.isdigit() else _ORDINAIS.get(bruto)
    # "1 e 2" / "1, 2 e 3": sao varias escolhas, nao um pedido novo
    if not numero or not _segmentos(resto) or re.match(r"\d{1,2}\b(?!\s*[a-z])", resto):
        return None
    return numero, resto


def contexto_catalogo(texto_atual, textos_anteriores=None):
    """Devolve um bloco de texto com produtos reais em estoque, ou ''."""
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        return ""
    try:
        so_lab = _so_laboratorio(texto_atual, textos_anteriores, MAX_PRODUTOS)
        if so_lab:
            print("[CATALOGO] mensagem so de laboratorio")
            return (
                "\n\nCATALOGO REAL DA FARMACIA (consultado agora no estoque; use ISTO para esta mensagem "
                "do cliente, tem prioridade sobre a tabela fixa de precos):\n" + so_lab + "\n" + REGRAS
            )
        texto_catalogo = texto_atual
        aviso_escolha = ""
        escolha = _escolha_numerica(texto_atual)
        if escolha and textos_anteriores:
            # cliente respondeu so com um numero: refaz a busca do ultimo pedido de produto
            for t in reversed(textos_anteriores[-4:]):
                if not _escolha_numerica(t) and _segmentos(t):
                    texto_catalogo = t
                    aviso_escolha = (
                        f"ATENCAO: o cliente respondeu APENAS com o numero {escolha}. Olhe a SUA ULTIMA MENSAGEM: "
                        f"se ela era uma lista de opcoes (conte de cima para baixo), o cliente ESCOLHEU a opcao {escolha} dessa lista "
                        f"(use exatamente o item e o preco dessa opcao, conferindo no catalogo abaixo); se ela perguntava "
                        f"a quantidade, entao {escolha} e a quantidade. NUNCA diga que o produto nao esta na tabela de "
                        f"precos nem que houve confusao: o catalogo abaixo e a fonte oficial.\n"
                    )
                    print(f"[CATALOGO] mensagem so de escolha ({escolha}): reusando busca anterior")
                    break
        segmentos = _segmentos(texto_catalogo)
        mista = _escolha_com_pergunta(texto_atual) if not escolha else None
        if mista and textos_anteriores:
            for t in reversed(textos_anteriores[-4:]):
                if not _escolha_numerica(t) and _segmentos(t):
                    segmentos = (_segmentos(t)[:2] + _segmentos(mista[1]))[:4]
                    aviso_escolha = (
                        f"ATENCAO: a mensagem do cliente tem DUAS partes. (A) Ele ESCOLHEU a opcao {mista[0]} da lista "
                        f"da SUA ULTIMA MENSAGEM (conte de cima para baixo): confirme esse item com nome e preco. "
                        f"(B) Ele TAMBEM pediu: \"{mista[1]}\". Responda as DUAS partes na mesma mensagem, "
                        f"comecando pela confirmacao do item escolhido. Se a sua ultima mensagem nao tinha lista de "
                        f"opcoes, trate {mista[0]} como quantidade.\n"
                    )
                    print(f"[CATALOGO] escolha ({mista[0]}) + pedido novo na mesma mensagem")
                    break
        if not segmentos:
            return ""
        # mensagem so com dose (ex.: "40mg", "o de 10mg"): junta com o remedio da mensagem anterior.
        # Se a mensagem ja tem o NOME de um remedio, NAO junta nada (evita misturar pedidos).
        def _so_doses(lista):
            return bool(lista) and all(re.fullmatch(r"\d+(mg|g|ml|mcg|ui)", t) for t in lista)

        if len(segmentos) == 1 and textos_anteriores and _so_doses(segmentos[0]):
            atual = segmentos[0]
            extra = []
            for t in reversed(textos_anteriores[-3:]):
                cand = [x for x in _tokens(t) if x not in atual and not re.fullmatch(r"\d+(mg|g|ml|mcg|ui)", x)]
                if cand:
                    extra = cand[:2]
                    break
            if extra:
                segmentos = [extra + atual]
        # palavras de FINALIDADE citadas pelo cliente ("adesivo PARA espinha", "pomada PRA assadura")
        sem = _sem_acento(texto_catalogo)
        finalidades = set()
        for m in re.finditer(r"\b(?:para|pra|contra)\s+(?:a |o |as |os |uma |um )?([a-z]{4,})", sem):
            finalidades.update(_tokens(m.group(1)))
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=len(segmentos)) as ex:
            resultados = list(ex.map(_procurar, segmentos))
        limite = MAX_PRODUTOS if len(segmentos) == 1 else 12
        partes = []
        for tk, (achados, usados, soltou) in zip(segmentos, resultados):
            tk = _corrigir(tk)[:4]
            pedido = " ".join(tk)
            marca_info = None
            if not achados or (soltou and tk and tk[0] not in usados):
                marca_info = _equivalentes_da_marca(tk)
            if marca_info:
                marca, principio, controlado, equivalentes = marca_info
                if equivalentes:
                    acao = (
                        "este medicamento (CONTROLADO/com receita): NAO feche a venda nem troque por conta propria; "
                        "se o cliente quiser, responda TRANSFERIR_FARMACEUTICO para o farmaceutico confirmar"
                        if controlado else
                        "este medicamento: pergunte se o cliente quer uma destas opcoes"
                    )
                    partes.append(
                        f"MESMO PRINCIPIO ATIVO - o cliente pediu a marca \"{marca}\", cujo principio ativo e "
                        f"{principio}. A farmacia TEM {principio} (itens abaixo), de outra marca e/ou dose. "
                        f"Comece a resposta dizendo que temos {principio} (o mesmo principio ativo de {marca}) e "
                        f"cite os itens; so depois avise, sem alarde, que a marca {marca} em si nao esta no estoque. "
                        f"Confira a dose pedida e diga se ela e diferente. Nunca diga que e 'igual' ou 'equivalente': "
                        f"diga 'mesmo principio ativo'. Para {acao}:\n"
                        + "\n".join(_linhas(equivalentes, limite))
                    )
                elif controlado:
                    partes.append(
                        f"CONTROLADO SEM CONSULTA - o cliente pediu {marca} ({principio}), medicamento CONTROLADO. "
                        f"O catalogo automatico NAO consegue confirmar estoque de controlados. NAO diga que nao temos e "
                        f"NAO diga que temos. Explique que medicamentos controlados sao confirmados pelo farmaceutico, "
                        f"e responda TRANSFERIR_FARMACEUTICO para ele verificar a disponibilidade e a receita."
                    )
                else:
                    partes.append(f"NAO ENCONTRADO NO ESTOQUE - cliente pediu: \"{pedido}\"")
            elif not achados:
                partes.append(f"NAO ENCONTRADO NO ESTOQUE - cliente pediu: \"{pedido}\"")
            elif soltou and any(t in finalidades for t in tk if t not in usados):
                # o que faltou e a FINALIDADE pedida: os itens achados so combinam numa palavra
                # solta e nao servem ao cliente -> tratar como nao encontrado (encomenda)
                partes.append(
                    f"NAO ENCONTRADO NO ESTOQUE - cliente pediu: \"{pedido}\" (nao ha produto "
                    f"especifico para essa finalidade; NAO ofereca itens parecidos)"
                )
            elif soltou:
                faltou = " ".join(t for t in tk if t not in usados)
                partes.append(
                    f"PARCIAL - cliente pediu: \"{pedido}\". NAO existe no estoque com \"{faltou}\"; "
                    f"abaixo ha so itens de \"{' '.join(usados)}\" (NAO sao o que o cliente pediu: "
                    f"avise que \"{faltou}\" nao esta disponivel e pergunte se quer uma destas opcoes):\n"
                    + "\n".join(_linhas(achados, limite))
                )
            else:
                partes.append(
                    f"ENCONTRADO - cliente pediu: \"{pedido}\" -> {len(achados)} item(ns) com estoque:\n"
                    + "\n".join(_linhas(achados, limite))
                )
        print(f"[CATALOGO] segmentos={len(segmentos)} encontrados={sum(1 for r in resultados if r[0])}")
        # aviso FIXO para tiras de glicemia: so servem no aparelho da mesma marca
        sem_pedido = _sem_acento(texto_catalogo)
        if re.search(r"glic|tira|fita", sem_pedido) and any("TIRA" in (p or "").upper() for p in partes):
            partes.append(
                "AVISO OBRIGATORIO (TIRAS DE GLICEMIA): tira de glicemia so funciona no aparelho (glicosimetro) "
                "da MESMA marca. Na sua resposta, ANTES de listar as tiras, diga com clareza que as tiras abaixo "
                "so servem em aparelho da marca delas (ex.: Accu-Chek) e NAO servem em aparelho de outra marca "
                "(ex.: G-Tech, OneTouch). Depois pergunte qual aparelho o cliente tem. Nao pergunte 'qual voce "
                "gostaria de levar' antes de saber o aparelho."
            )
        return (
            "\n\nCATALOGO REAL DA FARMACIA (consultado agora no estoque; use ISTO para esta mensagem "
            "do cliente, tem prioridade sobre a tabela fixa de precos):\n"
            + aviso_escolha + "\n".join(partes) + "\n" + REGRAS
        )
    except Exception as e:
        print(f"[CATALOGO] BANCO INDISPONIVEL ({type(e).__name__}):", e)
        return (
            "\n\nCATALOGO INDISPONIVEL - o sistema de consulta de estoque esta com instabilidade neste momento. "
            "REGRAS ABSOLUTAS para esta resposta: (1) NAO diga que o produto nao existe, que nao temos ou que esta "
            "em falta; (2) NAO informe preco nem estoque, e NAO use a tabela fixa de precos; (3) NAO responda "
            "TRANSFERIR_ENCOMENDA nem TRANSFERIR_FARMACEUTICO por causa disso; (4) peca desculpas de forma simpatica, "
            "explique que o sistema de consulta de estoque esta com uma instabilidade momentanea e peca para o "
            "cliente tentar novamente em alguns minutos; (5) NAO feche nem confirme pedidos agora."
        )
