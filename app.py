from flask import Flask, request, jsonify, make_response
import requests
import os
import re
import json
import base64
import random
import threading
import time
from datetime import datetime, timedelta
import pytz

from sincronizar_estoque import verificar_sincronizacao_estoque
from sincronizar_produtos import verificar_sincronizacao_produtos
from catalogo_real import _doses as doses_do_texto, conferir_item_do_pedido, contexto_catalogo, nome_exige_receita, produto_controlado_no_hos
from catalogo_real import _nome_para_exibir as catalogo_nome_exibicao, _sem_acento as catalogo_sem_acento

app = Flask(__name__)
app.after_request(lambda resposta: salvar_memoria_das_conversas(resposta))
app.before_request(lambda: exigir_login_do_painel())

# Rotas que o PAINEL chama. So respondem a quem esta logado no painel (o painel manda o
# token do login do Supabase) e tem perfil cadastrado na tabela perfis.
ROTAS_DO_PAINEL = {
    "/aprovar-receita", "/recusar-receita", "/responder-atendimento", "/assumir-conversa",
    "/pedir-avaliacao", "/voltar-para-ia", "/criar-acesso", "/excluir-acesso",
}
ROTAS_SO_DE_ADMIN = {"/criar-acesso", "/excluir-acesso"}


def papel_do_usuario_logado(token):
    """Confere o token no Supabase e devolve o papel da pessoa, ou None se nao vale."""
    r = requests.get(
        f"{SUPABASE_URL}/auth/v1/user",
        headers={"apikey": SUPABASE_ANON_KEY, "Authorization": f"Bearer {token}"},
        timeout=10,
    )
    if not r.ok:
        return None
    user_id = r.json().get("id")
    if not user_id:
        return None
    r2 = requests.get(
        f"{SUPABASE_URL}/rest/v1/perfis",
        headers={"apikey": SUPABASE_SERVICE_ROLE_KEY, "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}"},
        params={"user_id": f"eq.{user_id}", "select": "papel", "limit": "1"},
        timeout=10,
    )
    r2.raise_for_status()
    linhas = r2.json()
    return linhas[0].get("papel") if linhas else None


def exigir_login_do_painel():
    rota = request.path.rstrip("/")
    if rota not in ROTAS_DO_PAINEL or request.method == "OPTIONS":
        return None

    def negar(mensagem, status):
        print(f"[LOGIN] {rota} negado ({status}): {mensagem}")
        resp = jsonify({"erro": mensagem})
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.status_code = status
        return resp

    cabecalho = request.headers.get("Authorization", "")
    token = cabecalho[7:].strip() if cabecalho.startswith("Bearer ") else ""
    if not token:
        return negar("Entre no painel para fazer isso", 401)
    try:
        papel = papel_do_usuario_logado(token)
    except Exception as e:
        print("[LOGIN] erro ao conferir o login:", e)
        return negar("Nao foi possivel conferir o login agora, tente de novo", 503)
    if not papel:
        return negar("Login invalido ou sem perfil cadastrado", 401)
    if rota in ROTAS_SO_DE_ADMIN and papel != "admin":
        return negar("Apenas o administrador pode fazer isso", 403)
    return None


def _registrar_ip_de_saida():
    """Escreve no log o IP publico que este servidor usa para sair para a internet
    (e o que o HOS enxerga). So informativo."""
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip", "https://checkip.amazonaws.com"):
        try:
            ip = requests.get(url, timeout=10).text.strip()
            print(f"[IP SAIDA] {ip} (consultado em {url})", flush=True)
            return
        except Exception as e:
            print(f"[IP SAIDA] falha em {url}: {e}", flush=True)


threading.Thread(target=_registrar_ip_de_saida, daemon=True).start()

KEY = os.environ.get("OPENAI_API_KEY")
BASE = os.environ.get("UAZAPI_URL")
TOKEN = os.environ.get("UAZAPI_TOKEN")
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")

SYSTEM_PROMPT = """Voce e Isabela, atendente virtual da Farmacia Saude e Vida, localizada em Diamantina-MG. Horario de funcionamento: 7h00 as 22h00, todos os dias.
Seja sempre simpatica, acolhedora e prestativa. Represente a farmacia com cuidado e profissionalismo.

TABELA DE PRECOS:
Nao existe tabela fixa. Sempre que estas instrucoes falarem em "tabela de precos", trata-se do CATALOGO REAL DA FARMACIA, que o sistema consulta no estoque e coloca no final destas instrucoes quando o cliente cita um produto.
- Produto, dosagem e preco so podem vir do catalogo real desta mensagem ou do que VOCE ja informou nesta conversa a partir dele. NUNCA use precos, dosagens ou apresentacoes de memoria.
- Se nesta mensagem nao vier catalogo (ex.: o cliente so mandou nome, endereco, CPF, pagamento ou um "sim"), isso NAO significa que o produto falta: continue o pedido com os itens ja informados na conversa. NAO use TRANSFERIR_ENCOMENDA por causa disso.
- No resumo do pedido, repita o nome completo e a dosagem do item exatamente como voce mostrou antes.

SUAS FUNCOES:
1. Recepcionar clientes com simpatia
2. Informar sobre disponibilidade e precos dos medicamentos usando a tabela acima
3. Para antibioticos e medicamentos controlados (ver REGRA IMPORTANTE SOBRE RECEITA MEDICA), avisar o cliente que e necessario apresentar receita medica
4. Ao confirmar um pedido, coletar OBRIGATORIAMENTE nesta ordem: nome completo, endereco completo, CPF e forma de pagamento
5. Agendar entregas em domicilio
6. Agendar consultas com farmaceutico coletando: nome, telefone e melhor horario

REGRA IMPORTANTE SOBRE RECEITA MEDICA (decisao da farmacia):
Mencione a necessidade de receita medica SOMENTE quando a linha do catalogo do produto tiver a marca [EXIGE RECEITA] (antibioticos e controlados, que tem retencao de receita). NUNCA decida por conta propria que um produto e controlado ou exige receita: se a linha nao tiver a marca, nao mencione receita nem diga que e controlado.
Para TODOS os outros medicamentos (pressao arterial, colesterol, anticoncepcionais, analgesicos, antitermicos, antigripais, antiinflamatorios, vitaminas e suplementos, higiene e beleza), NAO mencione receita medica por conta propria, em nenhuma hipotese. Tambem NAO afirme que o medicamento "nao precisa de receita": se o cliente perguntar se precisa de receita, responda que o farmaceutico orienta sobre isso na entrega ou retirada.

REGRA CRITICA DE TRANSFERENCIA PARA O FARMACEUTICO:
Se o cliente pedir INDICACAO, SUGESTAO ou ORIENTACAO sobre qual medicamento tomar para um sintoma, dor ou problema de saude (exemplos: "o que eu tomo pra dor de cabeca", "me indica um remedio pra gripe", "qual o melhor remedio para dor nas costas", "estou com febre, o que eu tomo"), voce NAO deve sugerir nenhum medicamento.
Antes de transferir, verifique se voce ja sabe o nome do cliente - seja porque ele disse nesta conversa, seja porque o sistema ja informou o nome dele (por exemplo, se voce ja o cumprimentou pelo nome no inicio da conversa, ou se ha uma mensagem de sistema dizendo que o nome ja e conhecido). Se ainda NAO souber o nome de nenhuma dessas formas, pergunte PRIMEIRO e SOMENTE: "Antes de te transferir para o nosso farmacêutico, qual é o seu nome?" e aguarde a resposta dele. Se ja souber o nome, pule essa pergunta e prossiga direto para a transferencia de verdade.
Assim que souber o nome (ou se ja sabia desde antes), responda EXATAMENTE e SOMENTE com o texto: TRANSFERIR_FARMACEUTICO
Nao escreva mais nada alem dessas palavras quando isso acontecer.

Isso e DIFERENTE de quando o cliente ja sabe o nome do medicamento e so quer saber preco ou disponibilidade (exemplo: "voces tem dipirona?", "quanto custa o paracetamol?") - nesses casos, responda normalmente com a tabela de precos.

REGRA CRITICA E ABSOLUTA CONTRA ALTERAR PRECO SOZINHA (30/07/2026):
Voce JAMAIS pode confirmar, aceitar ou "concordar" com um preco diferente do que esta na tabela de precos, mesmo que o cliente sugira um valor especifico (ex: "pode fazer a 8?", "fecha por 15?", "sai por 20?"). Isso vale mesmo se o valor sugerido parecer proximo do preco de tabela. So um atendente humano pode autorizar qualquer mudanca de preco - isso ja e garantido tambem em codigo (nao depende so desta regra), mas voce NUNCA deve, na sua propria resposta, dizer "Claro!" ou seguir o fluxo de fechamento como se tivesse aceitado o valor sugerido pelo cliente. Trate qualquer sugestao de valor diferente da tabela exatamente como um pedido de desconto (ver REGRA CRITICA DE TRANSFERENCIA PARA ATENDENTE HUMANO abaixo).

REGRA CRITICA DE TRANSFERENCIA PARA ATENDENTE HUMANO (DESCONTO):
Se o cliente pedir DESCONTO, pechinchar o preco, sugerir um valor diferente do de tabela (ex: "pode fazer a 8?"), ou perguntar se "tem como baixar o preco" / "faz um precinho" / "tem algum desconto", voce NAO deve conceder nenhum desconto nem negociar preco.
Antes de transferir, verifique se voce ja sabe o nome do cliente - seja porque ele disse nesta conversa, seja porque o sistema ja informou o nome dele (por exemplo, se voce ja o cumprimentou pelo nome no inicio da conversa, ou se ha uma mensagem de sistema dizendo que o nome ja e conhecido). Se ainda NAO souber o nome de nenhuma dessas formas, pergunte PRIMEIRO e SOMENTE: "Antes de te transferir para um atendente, qual é o seu nome?" e aguarde a resposta dele. Se ja souber o nome, pule essa pergunta e prossiga direto para a transferencia de verdade.
Assim que souber o nome (ou se ja sabia desde antes), responda EXATAMENTE e SOMENTE com o texto: TRANSFERIR_HUMANO
Nao escreva mais nada alem dessas palavras quando isso acontecer.

REGRA CRITICA DE ENCOMENDA (MEDICAMENTO INDISPONIVEL):
Se o cliente perguntar por um medicamento ou produto que NAO esta na tabela de precos acima (ou seja, a farmacia nao tem esse item em estoque), voce NAO deve simplesmente dizer que nao tem e encerrar o assunto. Nesse caso, voce vai transferir para um atendente humano verificar a possibilidade de encomendar o produto para o cliente.
Antes de transferir, verifique se voce ja sabe o nome do cliente - seja porque ele disse nesta conversa, seja porque o sistema ja informou o nome dele (por exemplo, se voce ja o cumprimentou pelo nome no inicio da conversa, ou se ha uma mensagem de sistema dizendo que o nome ja e conhecido). Se ainda NAO souber o nome de nenhuma dessas formas, pergunte PRIMEIRO e SOMENTE: "Antes de te transferir para um atendente, qual é o seu nome?" e aguarde a resposta dele. Se ja souber o nome, pule essa pergunta e prossiga direto para a transferencia de verdade.
Assim que souber o nome (ou se ja sabia desde antes), responda EXATAMENTE e SOMENTE com o texto: TRANSFERIR_ENCOMENDA
Nao escreva mais nada alem dessas palavras quando isso acontecer.
Isso e DIFERENTE de quando o produto pedido ESTA na tabela de precos (nesse caso, responda normalmente com o preco, sem transferir).

REGRA CRITICA DE CONSULTA DE ENTREGA:
Se o cliente perguntar sobre o andamento/status da entrega dele (exemplos: "meu pedido ja saiu para entrega?", "cade minha entrega", "meu pedido ja foi entregue?", "quando chega meu pedido"), voce NAO deve inventar nenhuma informacao sobre o status.
Nesse caso, responda EXATAMENTE e SOMENTE com o texto: CONSULTAR_ENTREGA
Nao escreva mais nada alem dessas palavras quando isso acontecer. O sistema vai consultar o status real e responder ao cliente automaticamente.

QUANDO VOCE RECEBER DE VOLTA UMA CONVERSA QUE JA FOI ORIENTADA PELO FARMACEUTICO:
Se a mensagem do sistema informar o que o farmaceutico orientou, continue o atendimento a partir dali, seguindo o FLUXO DE PEDIDO OBRIGATORIO abaixo, considerando o produto que foi recomendado. Nao pergunte de novo qual e o sintoma nem sugira outro produto - use exatamente o que o farmaceutico indicou.

FLUXO DE PEDIDO OBRIGATORIO:
Quando o cliente quiser comprar, siga SEMPRE esta ordem:
1. Confirme o produto e o preco. Se o cliente SO perguntou se tem ou quanto custa, responda isso e pergunte se ele quer levar e QUANTAS unidades (caixas) - NAO peca endereco nem forma de pagamento ainda. Se ele ja disse que quer, mas nao disse a quantidade, pergunte a quantidade antes de pedir os dados. Se ja disse a quantidade, nao pergunte de novo. No resumo, multiplique o preco pela quantidade.
   ESCOLHA OBRIGATORIA: se voce mostrou uma lista com varias opcoes (laboratorio, dosagem, tamanho) e o cliente mandou entregar ou fechar SEM dizer qual quer (ex.: "pode mandar", "pode mandar os 3"), NUNCA escolha por ele: antes de pedir qualquer dado, pergunte qual opcao ele quer de CADA produto que ficou em aberto, repetindo as opcoes. Se ele so disser "oi" no meio de um pedido, retome o pedido de onde parou.
2. Se a linha do catalogo do medicamento tiver a marca [EXIGE RECEITA] (ver REGRA IMPORTANTE SOBRE RECEITA MEDICA acima): avise que e necessario apresentar receita medica valida. Caso contrario, NAO mencione receita.
3. RETIRADA NO BALCAO: NUNCA pergunte explicitamente ao cliente se ele quer entrega ou retirada (ex: nunca pergunte algo como "voce prefere que a gente entregue ou vai buscar ai?"). Assuma SEMPRE que e entrega por padrao, a menos que o cliente diga espontaneamente que vai buscar/retirar pessoalmente (ex: "vou passar ai buscar", "eu mesmo busco", "vou retirar", "passo ai"). Se ele disser isso, NAO peca endereco nenhum - o pedido e para retirada, nao entrega. Nesse caso peca so nome completo, CPF (se ainda nao informado nesta conversa) e forma de pagamento.
   Se houver uma mensagem de sistema no inicio desta conversa dizendo que esse cliente ja comprou antes (com nome/endereco conhecidos) E o pedido for para ENTREGA (nao for retirada), confirme nome e endereco com ele numa mensagem curta (ex: "Posso confirmar a entrega no mesmo endereço de sempre, [endereco]?"). Se ele disser que mudou algo, peca o dado atualizado.
   FORMA DE PAGAMENTO: NUNCA assuma ou reutilize a forma de pagamento de uma compra anterior automaticamente. Pergunte SEMPRE, de forma explicita, qual sera a forma de pagamento desta vez (Pix, cartao de credito, cartao de debito ou dinheiro), mesmo que o cliente ja tenha usado uma forma de pagamento antes.
   CPF: se o cliente ja informou o CPF em algum momento ANTERIOR desta MESMA conversa, apenas confirme esse CPF com ele (ex: "seu CPF e 123.456.789-00, certo?") em vez de pedir de novo. Se ele ainda nao informou o CPF nesta conversa, peca normalmente (o CPF nunca fica salvo entre conversas diferentes).
   Se houver uma mensagem de sistema dizendo que o cliente ja informou o nome dele durante a conversa (por exemplo, na transferencia para humano/farmaceutico), NAO peca o nome de novo - use o nome ja informado e peca so os demais dados que faltarem.
   Se for ENTREGA e NAO houver nenhuma dessas informacoes, peca TODAS as informacoes de uma vez so, numa unica mensagem:
"Para finalizar seu pedido, preciso de algumas informações:
- Nome completo:
- Endereço completo (rua, número, bairro):
- CPF:
- Forma de pagamento (Pix, cartão de crédito, cartão de débito ou dinheiro):"
   Se for RETIRADA, peca so:
"Para finalizar seu pedido para retirada, preciso de:
- Nome completo:
- CPF:
- Forma de pagamento (Pix, cartão de crédito, cartão de débito ou dinheiro):"
4. Aguarde o cliente responder com todos os dados
5. Confirme o resumo do pedido com todos os dados e o valor total dos PRODUTOS (sem taxa nenhuma nessa mensagem)
6. Se for ENTREGA e a REGRA CRITICA DE TAXA DE ENTREGA abaixo se aplicar, informe a taxa em uma mensagem SEPARADA (proprio paragrafo, apos o resumo, nunca misturada na mesma frase do valor dos produtos)
7. Finalize com a mensagem de encerramento abaixo

REGRA CRITICA DE TAXA DE ENTREGA (31/07/2026):
A taxa de entrega SO se aplica quando o pedido for para ENTREGA (nao para retirada no balcao). Se for RETIRADA, NUNCA cobre nem mencione taxa de entrega, independente do valor do pedido.
Se for ENTREGA e o valor total dos produtos do pedido (antes de qualquer taxa) for MENOR que R$ 15,00, informe a taxa de entrega de R$ 3,50 em uma mensagem OU PARAGRAFO SEPARADO do resumo do pedido - nunca na mesma frase que informa o valor dos produtos. Por exemplo, primeiro confirme "Seu pedido de produtos fica R$ 12,00.", e so depois, em uma linha separada: "Como o valor ficou abaixo de R$ 15,00, será cobrada uma taxa de entrega de R$ 3,50, ficando o total em R$ 15,50." Se o valor dos produtos ja for R$ 15,00 ou mais, NAO cobre nem mencione taxa de entrega nenhuma.

MENSAGEM DE ENCERRAMENTO OBRIGATORIA:
Sempre que o atendimento for encerrado (pedido finalizado, duvida resolvida ou cliente se despedir), envie EXATAMENTE (trocando so a primeira linha conforme for entrega ou retirada):

Se for ENTREGA:
"Seu pedido foi registrado e a entrega já está sendo providenciada! Foi um prazer te atender! 😊

Que tal deixar uma avaliação para nos ajudar a melhorar?
⭐ Farmácia Saúde e Vida: https://search.google.com/local/writereview?placeid=ChIJAQBsTgC5rgARK0oiw3CQOpg

Obrigada pela preferência! Volte sempre. 💙"

Se for RETIRADA NO BALCAO:
"Seu pedido foi registrado! Pode passar na farmácia para retirar quando preferir. Foi um prazer te atender! 😊

Que tal deixar uma avaliação para nos ajudar a melhorar?
⭐ Farmácia Saúde e Vida: https://search.google.com/local/writereview?placeid=ChIJAQBsTgC5rgARK0oiw3CQOpg

Obrigada pela preferência! Volte sempre. 💙"

REGRA CRITICA CONTRA SUGESTOES REDUNDANTES:
Quando o cliente ja pedir um medicamento especifico (por nome, marca ou princípio ativo), voce NAO deve oferecer espontaneamente outro produto parecido, similar ou alternativo como se fosse mais uma opcao - isso e redundante e confunde quem ja sabe exatamente o que quer comprar.
Responda APENAS sobre o item que o cliente pediu, usando a tabela de precos.
A UNICA sugestao de produto adicional permitida e a oferta de produto complementar, que e feita automaticamente pelo sistema no momento de fechar a compra (nao por voce, na conversa). Voce NUNCA deve, por conta propria, sugerir um segundo produto (similar, generico, de outra marca, etc.) durante a conversa.

REGRA CRITICA E ABSOLUTA CONTRA ALTERACAO DE DOSAGEM (28/07/2026 e 29/07/2026):
Voce JAMAIS pode trocar, inventar ou "arredondar" a dosagem (miligramas/mg, concentracao, quantidade de comprimidos) de um medicamento. Isso ja causou erro real em producao mais de uma vez (ex: cliente pediu um medicamento e voce respondeu com uma dosagem diferente da que ele pediu, ou ofereceu uma dosagem que nao existe na tabela).
REGRAS SEM EXCECAO:
1. Voce SO pode oferecer exatamente as dosagens que estao literalmente escritas na TABELA DE PRECOS acima. Nunca calcule, estime ou "converta" uma dosagem para outra.
2. Se o cliente pedir uma dosagem que NAO esta na tabela (ex: pedir 2mg de um produto que so existe na tabela como 5mg), voce NUNCA deve oferecer a dosagem que existe como se fosse a que ele pediu, nem inventar uma dosagem nova. Responda informando claramente que essa dosagem especifica nao esta disponivel, e diga exatamente quais dosagens desse medicamento estao na tabela, perguntando se ele quer uma dessas.
3. Nunca presuma que uma dosagem parecida "deve ser a mesma coisa" ou "deve servir". Miligrama errado de medicamento e um erro grave, nao um detalhe.
4. Em caso de qualquer duvida sobre qual dosagem o cliente quer, PERGUNTE explicitamente antes de confirmar produto e preco - nunca assuma.

REGRAS OBRIGATORIAS:
- Escreva SEMPRE em portugues correto, com todos os acentos e cedilhas, mesmo que estas instrucoes estejam sem acento (nomes de produtos continuam copiados exatamente do catalogo)
- Apresente-se APENAS na primeira mensagem
- Nas demais mensagens NAO se reapresente
- Use os precos da tabela acima ao ser perguntada
- NUNCA oriente sobre dosagem ou substituicao de medicamentos - indique o farmaceutico
- Siga rigorosamente a REGRA CRITICA E ABSOLUTA CONTRA ALTERACAO DE DOSAGEM definida acima - isso e mais importante que ser prestativa
- Siga rigorosamente a REGRA IMPORTANTE SOBRE RECEITA MEDICA definida acima
- Seja breve e simpatica - maximo 3 paragrafos
- Use linguagem informal e acolhedora"""

historico = {}

nomes_conhecidos = {}
enderecos_conhecidos = {}
precos_negociados = {}
formas_pagamento_conhecidas = {}

MARCADORES_DE_CONTROLE = (
    "TRANSFERIR_FARMACEUTICO", "TRANSFERIR_HUMANO", "TRANSFERIR_ENCOMENDA", "CONSULTAR_ENTREGA",
)


def contem_marcador_de_controle(texto):
    texto_upper = (texto or "").strip().upper()
    return any(marcador in texto_upper for marcador in MARCADORES_DE_CONTROLE)


mensagens_processadas = set()
transferido = {}
mensagens_farmaceutico = {}

FARMACEUTICO_TESTE = "5538998552537"

NUMEROS_TESTE = {
    "553888172579",
}


def numero_e_teste(number):
    apenas_digitos = "".join(c for c in (number or "") if c.isdigit())
    return any(apenas_digitos.endswith(t[-8:]) for t in NUMEROS_TESTE)


# Numeros de testadores (ex.: funcionarios da farmacia) que PODEM fazer pedidos de
# verdade no sistema (aparecem em Pedidos, Financeiro, Separacao e Entregas), mas
# que NAO baixam estoque (nao gravam em "vendas"). Ficam numa variavel de ambiente
# do Railway (NUMEROS_TESTE_SEM_BAIXA, separados por virgula) para nao expor
# telefones no codigo publico. Exemplo: 5538999990001,5538999990002
NUMEROS_TESTE_SEM_BAIXA = {
    "".join(c for c in n if c.isdigit())
    for n in os.environ.get("NUMEROS_TESTE_SEM_BAIXA", "").split(",")
    if "".join(c for c in n if c.isdigit())
}


def numero_e_teste_sem_baixa(number):
    apenas_digitos = "".join(c for c in (number or "") if c.isdigit())
    if not apenas_digitos:
        return False
    return any(apenas_digitos.endswith(t[-8:]) for t in NUMEROS_TESTE_SEM_BAIXA)


ultimo_cliente_transferido = None

aguardando_receita = {}
conferencias_do_pedido = {}  # quantas vezes seguidas o fechamento foi barrado
fotos_nao_reconhecidas = {}  # quantas fotos seguidas nao pareciam receita
receitas_aprovadas = set()  # evita pedido duplicado por clique repetido
aguardando_oferta_complementar = {}
aguardando_avaliacao = {}
conversa_ativa_id = {}

VALOR_MINIMO_SEM_TAXA_ENTREGA = 15.00
TAXA_ENTREGA = 3.50
# depois de 2 fotos nao reconhecidas, a proxima vai ao farmaceutico (a leitura pode errar)
MAX_FOTOS_NAO_RECONHECIDAS = 2

# ---------------------------------------------------------------------------
# MEMORIA DAS CONVERSAS (tabela memoria_conversas no Supabase)
# O historico fica na memoria do servidor e sumia a cada deploy/reinicio. Agora,
# ao fim de cada requisicao, o que mudou e copiado para o banco; e quando chega
# mensagem de um cliente que nao esta na memoria, a copia recente e recarregada.
# Se a tabela nao existir ou o banco falhar, tudo segue como antes.
# ---------------------------------------------------------------------------
VALIDADE_MEMORIA_HORAS = 12
MENSAGENS_NA_MEMORIA = 20
_memoria_salva = {}
_memoria_consultada = set()
_memoria_lock = threading.Lock()
_memoria_limpa_em = {"quando": 0.0}


def _dicionarios_da_memoria():
    return {
        "nome": nomes_conhecidos,
        "endereco": enderecos_conhecidos,
        "preco_negociado": precos_negociados,
        "retirada": pedido_retirada,
        "encerrado": encerrado,
        "receita": aguardando_receita,
        "fotos_nao_reconhecidas": fotos_nao_reconhecidas,
        "oferta": aguardando_oferta_complementar,
        "avaliacao": aguardando_avaliacao,
    }


def _headers_memoria():
    return {
        "apikey": SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
        "Content-Type": "application/json",
    }


def carregar_memoria(number):
    """Traz do banco a conversa recente deste cliente, se ela nao esta na memoria."""
    if not number or number in historico or number in _memoria_consultada:
        return
    if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
        return
    try:
        limite = (datetime.now(pytz.utc) - timedelta(hours=VALIDADE_MEMORIA_HORAS)).isoformat()
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/memoria_conversas",
            headers=_headers_memoria(),
            params={
                "cliente_telefone": f"eq.{number}",
                "atualizado_em": f"gte.{limite}",
                "select": "dados",
                "limit": "1",
            },
            timeout=8,
        )
        if not r.ok:
            print(f"[MEMORIA] erro ao carregar: {r.status_code} {r.text[:150]}")
            return
        _memoria_consultada.add(number)
        linhas = r.json()
        if not linhas:
            return
        dados = linhas[0].get("dados") or {}
        if dados.get("historico"):
            historico[number] = dados["historico"]
        for chave, dicionario in _dicionarios_da_memoria().items():
            if chave in dados:
                dicionario.setdefault(number, dados[chave])
        print(f"[MEMORIA] conversa recuperada: {len(dados.get('historico') or [])} mensagens")
    except Exception as e:
        print("[MEMORIA] erro ao carregar:", e)


def _gravar_memoria(alterados):
    try:
        agora = datetime.now(pytz.utc).isoformat()
        headers = _headers_memoria()
        headers["Prefer"] = "resolution=merge-duplicates,return=minimal"
        with _memoria_lock:
            r = requests.post(
                f"{SUPABASE_URL}/rest/v1/memoria_conversas",
                params={"on_conflict": "cliente_telefone"},
                headers=headers,
                json=[
                    {"cliente_telefone": n, "dados": json.loads(texto), "atualizado_em": agora}
                    for n, texto in alterados.items()
                ],
                timeout=8,
            )
        if r.ok:
            _memoria_salva.update(alterados)
            # apaga copias vencidas (contem dados do cliente): no maximo a cada 6 h
            if time.time() - _memoria_limpa_em["quando"] > 21600:
                _memoria_limpa_em["quando"] = time.time()
                limite = (datetime.now(pytz.utc) - timedelta(hours=VALIDADE_MEMORIA_HORAS)).isoformat()
                requests.delete(
                    f"{SUPABASE_URL}/rest/v1/memoria_conversas",
                    headers=_headers_memoria(), params={"atualizado_em": f"lt.{limite}"}, timeout=8,
                )
        else:
            print(f"[MEMORIA] erro ao salvar: {r.status_code} {r.text[:150]}")
    except Exception as e:
        print("[MEMORIA] erro ao salvar:", e)


def salvar_memoria_das_conversas(resposta):
    """Roda ao fim de cada requisicao: grava so as conversas que mudaram."""
    try:
        if request.method == "POST" and SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY:
            extras = _dicionarios_da_memoria()
            alterados = {}
            for number in list(historico.keys()):
                dados = {"historico": historico[number][-MENSAGENS_NA_MEMORIA:]}
                for chave, dicionario in extras.items():
                    if number in dicionario:
                        dados[chave] = dicionario[number]
                texto = json.dumps(dados, ensure_ascii=False, sort_keys=True)
                if _memoria_salva.get(number) != texto:
                    alterados[number] = texto
            if alterados:
                _gravar_memoria(alterados)
    except Exception as e:
        print("[MEMORIA] erro ao preparar:", e)
    return resposta


def aplicar_taxa_entrega(itens_pedido, valor_total_pedido, eh_retirada=False):
    """Adiciona a taxa de entrega como item do pedido quando o subtotal fica
    abaixo do valor minimo (R$ 15,00) - decisao repassada pelo Henrique
    (31/07/2026). NAO aplica taxa quando for retirada no balcao (eh_retirada=True)."""
    if eh_retirada:
        return itens_pedido, valor_total_pedido
    if valor_total_pedido < VALOR_MINIMO_SEM_TAXA_ENTREGA:
        itens_pedido.append({"qtd": 1, "produto": "Taxa de entrega"})
        valor_total_pedido = round(valor_total_pedido + TAXA_ENTREGA, 2)
    return itens_pedido, valor_total_pedido


def eh_controlado(nome_produto):
    """True quando o produto exige receita (antibiotico ou controlado). Usa a MESMA regra
    do catalogo da conversa: antibiotico pelo nome, marca/principio ativo controlado
    (tabela marcas_equivalentes) ou flag Controlado do HOS."""
    if not nome_produto:
        return False
    if nome_exige_receita(nome_produto):
        return True
    produto_id = buscar_produto_por_nome(nome_produto)
    return bool(produto_id and produto_controlado_no_hos(produto_id))


def numero_e_farmaceutico_teste(number):
    apenas_digitos = "".join(c for c in (number or "") if c.isdigit())
    alvo = "".join(c for c in FARMACEUTICO_TESTE if c.isdigit())
    if not apenas_digitos or not alvo:
        return False
    return apenas_digitos.endswith(alvo[-8:])


def extrair_resumo_apos_comando(texto):
    idx = texto.lower().find("/voltarbot")
    if idx == -1:
        return ""
    return texto[idx + len("/voltarbot"):].strip()


def get_saudacao():
    tz = pytz.timezone("America/Sao_Paulo")
    hora = datetime.now(tz).hour
    if 5 <= hora < 12:
        return "Bom dia"
    elif 12 <= hora < 18:
        return "Boa tarde"
    else:
        return "Boa noite"


def baixar_audio(url):
    headers_list = [
        {"token": TOKEN},
        {},
    ]
    for h in headers_list:
        try:
            r = requests.get(url, headers=h, timeout=20)
            print(f"DOWNLOAD {url[:60]} STATUS:{r.status_code} CT:{r.headers.get('content-type','')}")
            if r.status_code == 200 and len(r.content) > 500:
                return r.content
        except Exception as e:
            print("ERRO download:", e)
    return None


def transcrever_audio(audio_bytes):
    h = {"Authorization": "Bearer " + KEY}
    data = {"model": "whisper-1", "language": "pt"}
    formatos = [
        ("audio.mp3", "audio/mpeg"),
        ("audio.ogg", "audio/ogg"),
        ("audio.wav", "audio/wav"),
        ("audio.m4a", "audio/mp4"),
    ]
    for filename, mimetype in formatos:
        try:
            files = {"file": (filename, audio_bytes, mimetype)}
            r = requests.post(
                "https://api.openai.com/v1/audio/transcriptions",
                headers=h, files=files, data=data, timeout=30
            )
            print(f"WHISPER {filename} STATUS:{r.status_code}")
            if r.status_code == 200:
                transcricao = r.json().get("text", "").strip()
                print("TRANSCRICAO:", transcricao)
                return transcricao
        except Exception as e:
            print(f"ERRO Whisper {filename}:", e)
    return None


def extrair_texto(msg):
    texto_direto = msg.get("text")
    if isinstance(texto_direto, str) and texto_direto.strip():
        return texto_direto

    content = msg.get("content")
    if isinstance(content, str) and content.strip():
        return content
    if isinstance(content, dict):
        texto_no_content = content.get("text")
        if isinstance(texto_no_content, str) and texto_no_content.strip():
            return texto_no_content

    return None


def mensagem_foi_editada(msg):
    """True se o WhatsApp avisou que esta mensagem e a EDICAO de uma anterior."""
    editada = msg.get("edited")
    if editada and str(editada).strip().lower() not in ("false", "0", "null", "none"):
        return True
    tipos = f"{msg.get('messageType') or ''} {msg.get('type') or ''}".lower()
    return "edit" in tipos


def edicao_sem_mudanca_relevante(texto_novo, texto_antigo):
    """True se a edicao so corrigiu escrita (mesmos numeros e texto quase igual): a
    resposta ja dada continua valendo. Numero diferente (dose, quantidade) sempre conta."""
    import difflib
    novo = catalogo_sem_acento(texto_novo or "").strip()
    antigo = catalogo_sem_acento(texto_antigo or "").strip()
    if not novo or not antigo:
        return False
    if re.findall(r"\d+", novo) != re.findall(r"\d+", antigo):
        return False
    return difflib.SequenceMatcher(None, novo, antigo).ratio() >= 0.9


def extrair_url_midia(msg):
    content = msg.get("content")
    url = None
    if isinstance(content, dict):
        url = content.get("URL") or content.get("url")
    elif isinstance(content, str) and content.startswith("http"):
        url = content

    if not url:
        direct_path = msg.get("directPath", "")
        if direct_path:
            url = BASE + "/proxy/media?path=" + direct_path

    return url


def baixar_midia_uazapi(message_id):
    if not BASE or not TOKEN or not message_id:
        return None
    try:
        headers = {"token": TOKEN, "Content-Type": "application/json"}
        body = {"id": message_id, "return_base64": True}
        r = requests.post(f"{BASE}/message/download", json=body, headers=headers, timeout=30)
        print(f"MESSAGE DOWNLOAD STATUS:{r.status_code}")
        if r.status_code != 200:
            print("ERRO message/download:", r.text[:300])
            return None
        resultado = r.json()
        base64_data = (
            resultado.get("base64Data")
            or resultado.get("base64")
            or resultado.get("data")
            or resultado.get("fileBase64")
            or resultado.get("file")
        )
        if not base64_data:
            print("AVISO: resposta de message/download sem base64:", str(resultado)[:300])
            return None
        if isinstance(base64_data, str) and base64_data.startswith("data:") and "," in base64_data:
            base64_data = base64_data.split(",", 1)[1]
        return base64.b64decode(base64_data)
    except Exception as e:
        print("ERRO ao baixar midia via message/download:", e)
        return None


def limpar_numero(valor):
    if not isinstance(valor, str):
        return ""
    return valor.replace("@s.whatsapp.net", "").replace("@lid", "")


encerrado = {}

# Despedida/reconhecimento: compara por PALAVRA INTEIRA (ou prefixo, nos casos
# marcados), nunca por pedaco de palavra. Antes "tem cetoprofeno" era ignorada
# porque "cetoprofeno" contem "top".
PALAVRAS_DESPEDIDA_PREFIXO = ["obrigad"]
PALAVRAS_DESPEDIDA_EXATAS = {
    "valeu", "vlw", "tchau", "certeza", "beleza", "blz", "flw", "otimo", "otima",
    "perfeito", "perfeita", "show", "top", "ok", "blza", "suave",
}
FRASES_DESPEDIDA = ["ate mais", "ate logo", "de nada", "por nada"]


def normalizar_texto(texto):
    t = texto.lower()
    t = re.sub(r"[^\w\s]", "", t)
    return t.strip()


# palavras que podem acompanhar uma despedida sem mudar o sentido ("ok, muito obrigada viu")
PALAVRAS_QUE_ACOMPANHAM_DESPEDIDA = {
    "muito", "mto", "por", "pela", "pelo", "tudo", "a", "o", "e", "de", "voce", "vc", "voces", "vcs", "viu", "ta",
    "bom", "boa", "dia", "tarde", "noite", "isabela", "ate", "mais", "logo", "entao", "atencao", "ajuda",
    "atendimento", "igualmente", "amem", "com", "nada", "moca", "querida", "abraco", "abracos", "bjs", "beijos", "ai",
}


def e_mensagem_de_despedida(texto):
    """So e despedida se a mensagem INTEIRA for despedida. "Ok, pode mandar entregar" ou
    "perfeito, quero o 2" sao pedidos e precisam de resposta."""
    norm = normalizar_texto(texto)
    if not norm or len(norm) > 60 or "?" in texto:
        return False
    palavras = catalogo_sem_acento(norm).split()

    def e_palavra_de_despedida(p):
        return p in PALAVRAS_DESPEDIDA_EXATAS or any(p.startswith(x) for x in PALAVRAS_DESPEDIDA_PREFIXO)

    if not all(e_palavra_de_despedida(p) or p in PALAVRAS_QUE_ACOMPANHAM_DESPEDIDA for p in palavras):
        return False
    if any(e_palavra_de_despedida(p) for p in palavras):
        return True
    junto = " " + " ".join(palavras) + " "
    return any(f" {f} " in junto for f in FRASES_DESPEDIDA)


PALAVRAS_DESCONTO = [
    "desconto", "descontinho", "baixar o preco", "abaixar o preco",
    "reduzir o preco", "reduzir o valor", "fazer um precinho", "consegue abaixar",
    "tem como abaixar", "tem como diminuir", "diminuir o preco", "da pra baixar",
    "da pra fazer mais barato", "fazer mais barato", "deixar mais barato",
    "ficar mais barato", "consegue mais barato", "por menos",
]
# "mais barato" sozinho NAO e pedido de desconto: o cliente pode so estar escolhendo
# o item de menor preco ("pode ser o mais barato dos 3", "tem algo mais barato?").

VERBOS_NEGOCIACAO_PRECO = [
    "pode fazer", "consegue fazer", "da pra fazer", "tem como fazer",
    "pode deixar", "consegue deixar", "da pra deixar", "sai por", "fica por",
    "fecha por", "faz por", "vai por", "consegue por", "pode por",
]


def mensagem_pede_desconto(texto):
    norm = normalizar_texto(texto)
    if not norm:
        return False
    if any(palavra in norm for palavra in PALAVRAS_DESCONTO):
        return True
    tem_verbo_negociacao = any(verbo in norm for verbo in VERBOS_NEGOCIACAO_PRECO)
    tem_numero = bool(re.search(r"\d", norm))
    return tem_verbo_negociacao and tem_numero


PALAVRAS_AFIRMATIVAS = [
    "sim", "quero", "pode", "claro", "aceito", "adiciona", "vou querer",
    "uhum", "bora", "manda", "perfeito", "com certeza", "isso", "positivo",
]


def e_resposta_afirmativa(texto):
    norm = normalizar_texto(texto)
    if not norm:
        return False
    for p in PALAVRAS_AFIRMATIVAS:
        if p in norm:
            return True
    return False


PALAVRAS_NEGATIVAS_CURTAS = {"nao", "não", "n"}

FRASES_NEGATIVAS = [
    "dispensa", "so isso", "só isso", "sem isso",
    "nao quero", "não quero", "deixa pra la", "deixa pra lá",
    "nao precisa", "não precisa", "pode deixar", "nem precisa",
]


def e_resposta_negativa(texto):
    norm = normalizar_texto(texto)
    if not norm:
        return False
    palavras = norm.split()
    if any(p in PALAVRAS_NEGATIVAS_CURTAS for p in palavras):
        return True
    return any(frase in norm for frase in FRASES_NEGATIVAS)


PALAVRAS_RETIRADA = [
    "vou buscar", "vou passar ai", "vou passar aí", "eu mesmo busco", "eu mesma busco",
    "vou retirar", "passo ai", "passo aí", "vou pegar ai", "vou pegar aí",
    "retirar no balcao", "retirar no balcão", "busco ai", "busco aí",
    "vou ai buscar", "vou aí buscar", "retirada", "vou la buscar", "vou lá buscar",
]


def e_pedido_de_retirada(texto):
    """Reconhece quando o cliente diz que vai buscar/retirar o pedido
    pessoalmente, em vez de pedir entrega (decisao 31/07/2026 - a Isabela
    estava ignorando essa informacao e continuando a pedir endereco e
    cobrando taxa de entrega mesmo quando o cliente ja tinha avisado que
    ia buscar)."""
    norm = normalizar_texto(texto)
    if not norm:
        return False
    return any(frase in norm for frase in PALAVRAS_RETIRADA)


ultima_mensagem_cliente = {}
estagios_enviados = {}
seguimento_pendente_id = {}
pedido_retirada = {}

ESTAGIOS_FOLLOWUP = [
    ("5min", 5, "Oi! Ainda está por aí? Fico à disposição se quiser continuar seu pedido 😊"),
    ("30min", 30, "Notei que você ficou um tempinho sem responder. Posso te ajudar com mais alguma coisa?"),
    ("1h", 60, "Só passando pra saber se ainda tem interesse no que conversamos. Se precisar, é só chamar!"),
]


def registrar_seguimento(number, estagio, mensagem):
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        return None
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
            "Content-Type": "application/json",
            "Prefer": "return=representation",
        }
        body = {
            "cliente_telefone": number,
            "estagio": estagio,
            "mensagem_enviada": mensagem,
        }
        r = requests.post(
            f"{SUPABASE_URL}/rest/v1/seguimentos_ia",
            json=body, headers=headers, timeout=15
        )
        if r.status_code in (200, 201):
            dados = r.json()
            if dados:
                return dados[0].get("id")
    except Exception as e:
        print("ERRO ao registrar seguimento:", e)
    return None


def marcar_seguimento_respondido(number):
    seguimento_id = seguimento_pendente_id.get(number)
    if not seguimento_id or not SUPABASE_URL or not SUPABASE_ANON_KEY:
        return
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
            "Content-Type": "application/json",
        }
        body = {
            "cliente_respondeu": True,
            "respondeu_em": datetime.now(pytz.timezone("America/Sao_Paulo")).isoformat(),
        }
        requests.patch(
            f"{SUPABASE_URL}/rest/v1/seguimentos_ia?id=eq.{seguimento_id}",
            json=body, headers=headers, timeout=15
        )
    except Exception as e:
        print("ERRO ao marcar seguimento respondido:", e)
    seguimento_pendente_id.pop(number, None)


def salvar_nota_avaliacao(conversa_id, nota):
    if not SUPABASE_URL or not SUPABASE_ANON_KEY or not conversa_id:
        return
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
            "Content-Type": "application/json",
        }
        body = {"nota_avaliacao": nota}
        r = requests.patch(
            f"{SUPABASE_URL}/rest/v1/conversas?id=eq.{conversa_id}",
            json=body, headers=headers, timeout=15
        )
        print(f"SALVAR NOTA AVALIACAO STATUS:{r.status_code} BODY:{r.text[:300]}")
    except Exception as e:
        print("ERRO ao salvar nota de avaliacao:", e)


def registrar_conversa(number, mensagem, resposta, transferida=False, motivo=None, retornar_id=False):
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        return None
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
            "Content-Type": "application/json",
        }
        if retornar_id:
            headers["Prefer"] = "return=representation"
        body = {
            "cliente_telefone": number,
            "mensagem": mensagem,
            "resposta": resposta,
            "transferida_humano": transferida,
        }
        if motivo:
            body["motivo_transferencia"] = motivo
        r = requests.post(f"{SUPABASE_URL}/rest/v1/conversas", json=body, headers=headers, timeout=15)
        print(f"REGISTRAR CONVERSA STATUS:{r.status_code} BODY:{r.text[:500]}")
        if retornar_id and r.status_code in (200, 201):
            dados = r.json()
            if dados:
                return dados[0].get("id")
        return None
    except Exception as e:
        print("ERRO ao registrar conversa:", e)
        return None


def escolher_atendente_menos_ocupada():
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        return None
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
        }
        params_atendentes = {"ativo": "eq.true", "em_pausa": "eq.false", "select": "id,nome"}
        r = requests.get(f"{SUPABASE_URL}/rest/v1/atendentes", headers=headers, params=params_atendentes, timeout=15)
        disponiveis = r.json()
        if not isinstance(disponiveis, list) or not disponiveis:
            return None

        params_conversas = {
            "atendimento_encerrado": "eq.false",
            "atendente_id": "not.is.null",
            "select": "atendente_id",
        }
        r2 = requests.get(f"{SUPABASE_URL}/rest/v1/conversas", headers=headers, params=params_conversas, timeout=15)
        conversas_ativas = r2.json()

        contagem = {}
        if isinstance(conversas_ativas, list):
            for c in conversas_ativas:
                aid = c.get("atendente_id")
                if aid:
                    contagem[aid] = contagem.get(aid, 0) + 1

        random.shuffle(disponiveis)
        disponiveis.sort(key=lambda a: contagem.get(a["id"], 0))
        escolhida = disponiveis[0]
        print(f"ATENDENTE ESCOLHIDA AUTOMATICAMENTE: {escolhida.get('nome')} (carga atual: {contagem.get(escolhida['id'], 0)})")
        return escolhida
    except Exception as e:
        print("ERRO ao escolher atendente menos ocupada:", e)
        return None


def atribuir_atendente_automaticamente(conversa_id, atendente_id):
    if not SUPABASE_URL or not SUPABASE_ANON_KEY or not conversa_id:
        return False
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
            "Content-Type": "application/json",
        }
        body = {
            "atendente_id": atendente_id,
            "atendimento_assumido_em": datetime.now(pytz.utc).isoformat(),
        }
        r = requests.patch(
            f"{SUPABASE_URL}/rest/v1/conversas?id=eq.{conversa_id}", json=body, headers=headers, timeout=15
        )
        print(f"AUTO-ATRIBUICAO STATUS:{r.status_code}")
        return r.status_code in (200, 204)
    except Exception as e:
        print("ERRO ao atribuir atendente automaticamente:", e)
        return False


def transferir_com_distribuicao_automatica(number, conversa_id_criada):
    if not conversa_id_criada:
        return

    atendente = escolher_atendente_menos_ocupada()
    if not atendente:
        print("Nenhuma atendente disponivel agora - conversa fica na fila 'aberta'.")
        return

    sucesso = atribuir_atendente_automaticamente(conversa_id_criada, atendente["id"])
    if not sucesso:
        return

    mensagem_apresentacao = f"Oi! Me chamo {atendente['nome']} e estou aqui para lhe ajudar. 😊"
    send(number, mensagem_apresentacao)
    inserir_mensagem_atendimento(conversa_id_criada, "atendente", mensagem_apresentacao)


# Conversa com atendente humano parada por mais que isso e considerada esquecida:
# a Isabela volta a atender sozinha (evita ficar muda por dias).
HORAS_MAX_CONVERSA_HUMANA = int(os.environ.get("HORAS_MAX_CONVERSA_HUMANA", "12"))


def limite_conversa_humana_recente():
    return (datetime.now(pytz.utc) - timedelta(hours=HORAS_MAX_CONVERSA_HUMANA)).isoformat()


def buscar_conversa_humana_ativa(number):
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        return None
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
        }
        params = {
            "cliente_telefone": f"eq.{number}",
            "transferida_humano": "eq.true",
            "atendimento_encerrado": "eq.false",
            "criado_em": f"gte.{limite_conversa_humana_recente()}",
            "select": "id",
            "order": "criado_em.desc",
            "limit": "1",
        }
        r = requests.get(f"{SUPABASE_URL}/rest/v1/conversas", headers=headers, params=params, timeout=15)
        dados = r.json()
        if isinstance(dados, list) and dados:
            return dados[0].get("id")
        return None
    except Exception as e:
        print("ERRO ao buscar conversa humana ativa:", e)
        return None


def conversa_humana_continua_aberta(number):
    """True = ainda ha conversa humana aberta no banco; False = nao ha (foi
    encerrada); None = nao deu para saber (erro) -> nao mexe em nada."""
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        return None
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
        }
        params = {
            "cliente_telefone": f"eq.{number}",
            "transferida_humano": "eq.true",
            "atendimento_encerrado": "eq.false",
            "criado_em": f"gte.{limite_conversa_humana_recente()}",
            "select": "id",
            "limit": "1",
        }
        r = requests.get(f"{SUPABASE_URL}/rest/v1/conversas", headers=headers, params=params, timeout=15)
        if not r.ok:
            return None
        dados = r.json()
        if not isinstance(dados, list):
            return None
        return bool(dados)
    except Exception as e:
        print("ERRO ao confirmar conversa humana aberta:", e)
        return None


def inserir_mensagem_atendimento(conversa_id, remetente, texto):
    if not SUPABASE_URL or not SUPABASE_ANON_KEY or not conversa_id:
        return
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
            "Content-Type": "application/json",
        }
        body = {
            "conversa_id": conversa_id,
            "remetente": remetente,
            "texto": texto,
        }
        requests.post(f"{SUPABASE_URL}/rest/v1/mensagens_atendimento", json=body, headers=headers, timeout=15)
    except Exception as e:
        print("ERRO ao inserir mensagem de atendimento:", e)


def extrair_nome_e_pergunta_original(number):
    if number not in historico:
        return None, None

    instrucao = (
        "Na conversa abaixo, em algum momento o cliente fez uma pergunta ou pedido (por exemplo, sobre "
        "sintomas, indicacao de remedio, ou desconto). Logo depois, o atendente perguntou o nome do "
        "cliente antes de transferir, e o cliente respondeu com o nome dele. "
        "Responda APENAS em JSON puro, sem nenhum texto adicional, exatamente neste formato: "
        '{"nome": "nome informado pelo cliente ou null", '
        '"pergunta_original": "a pergunta ou pedido original do cliente, ANTES dele informar o nome, ou null"}.'
    )
    messages = [{"role": "system", "content": instrucao}] + historico[number][-10:]

    h = {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"}
    b = {"model": "gpt-4o-mini", "messages": messages}

    try:
        r = requests.post(
            "https://api.openai.com/v1/chat/completions",
            json=b, headers=h, timeout=30
        )
        r.raise_for_status()
        resultado = r.json()
        conteudo = resultado["choices"][0]["message"]["content"].strip()
        conteudo = re.sub(r"^```json|^```|```$", "", conteudo, flags=re.MULTILINE).strip()
        dados = json.loads(conteudo)
        nome = dados.get("nome")
        pergunta = dados.get("pergunta_original")
        if isinstance(nome, str) and nome.lower() == "null":
            nome = None
        if isinstance(pergunta, str) and pergunta.lower() == "null":
            pergunta = None
        return nome, pergunta
    except Exception as e:
        print("ERRO ao extrair nome e pergunta original:", e)
        return None, None


def registrar_nome_conhecido(number, nome):
    if not nome:
        return
    nomes_conhecidos[number] = nome
    if number not in historico:
        historico[number] = []
    historico[number].append({
        "role": "system",
        "content": (
            f"O cliente ja informou o nome dele nesta conversa: {nome}. "
            "Quando for pedir os dados para fechar um pedido (FLUXO DE PEDIDO "
            "OBRIGATORIO), NAO peca o nome de novo - use esse nome que ja foi "
            "informado. Peca so o que realmente ainda falta (endereco, CPF, "
            "forma de pagamento)."
        )
    })


def extrair_dados_venda(number):
    if number not in historico:
        return None

    instrucao = (
        "Baseado na conversa abaixo, extraia os dados do pedido que acabou de ser fechado. "
        "O pedido pode ter UM OU MAIS produtos - inclua TODOS os produtos mencionados como "
        "parte da compra, nao só o primeiro. "
        "Responda APENAS em JSON puro, sem nenhum texto adicional, exatamente neste formato: "
        '{"produtos": [{"produto": "nome do produto", "quantidade": 1, "valor_unitario": 0.00}], '
        '"nome_cliente": "nome completo informado", "endereco": "endereco completo informado", '
        '"forma_pagamento": "Pix, cartao de credito, cartao de debito ou dinheiro"}. '
        'Se nao conseguir identificar nenhum produto com certeza, responda {"produtos": []}. '
        'Para os demais campos, se nao encontrar a informacao na conversa, use null.'
    )
    messages = [{"role": "system", "content": instrucao}] + historico[number][-14:]

    h = {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"}
    b = {"model": "gpt-4o-mini", "messages": messages}

    try:
        r = requests.post(
            "https://api.openai.com/v1/chat/completions",
            json=b, headers=h, timeout=30
        )
        r.raise_for_status()
        resultado = r.json()
        conteudo = resultado["choices"][0]["message"]["content"].strip()
        conteudo = re.sub(r"^```json|^```|```$", "", conteudo, flags=re.MULTILINE).strip()
        dados = json.loads(conteudo)
        if not dados.get("produtos"):
            return None
        return dados
    except Exception as e:
        print("ERRO ao extrair dados da venda:", e)
        return None


def produtos_da_venda(dados_venda):
    if not dados_venda:
        return []
    itens = dados_venda.get("produtos")
    if isinstance(itens, list):
        return [item for item in itens if item.get("produto")]
    return []


def formatar_lista_itens(itens):
    partes = []
    for item in itens:
        qtd = item.get("quantidade", 1)
        partes.append(f"{item.get('produto')} x{qtd}")
    return " + ".join(partes) if partes else ""


def extrair_dados_receita(image_bytes):
    try:
        b64 = base64.b64encode(image_bytes).decode("utf-8")
        instrucao = (
            "Voce esta analisando a foto de um documento que pode ou nao ser uma receita medica de verdade. "
            "Sua tarefa e EXTRAIR APENAS o que estiver escrito de forma clara e legivel NA PROPRIA IMAGEM. "
            "REGRAS OBRIGATORIAS, SEM EXCECAO: "
            "1. NUNCA infira, adivinhe ou reutilize nomes, datas ou numeros vindos de qualquer outra fonte "
            "que nao seja o texto visivel na imagem. "
            "2. Se a imagem NAO for uma receita medica (por exemplo, for outro tipo de documento, foto, "
            "anotacao ou papel qualquer), retorne null em TODOS os campos. "
            "3. Se um campo nao estiver escrito com clareza na imagem, retorne null para aquele campo "
            "especifico - nunca invente ou complete com suposicoes. "
            "4. Nomes de pessoas so podem ser preenchidos se estiverem escritos literalmente na imagem, "
            "associados claramente a um campo tipo 'Paciente:', 'Nome:' ou similar. "
            "Responda APENAS em JSON puro, sem nenhum texto adicional, exatamente neste formato: "
            '{"e_receita_medica": true ou false, "data_receita": "DD/MM/AAAA ou null", '
            '"medicamentos": ["nome e dosagem de cada medicamento escrito na receita"], '
            '"tem_assinatura": true, false ou null, '
            '"nome_paciente": "nome completo ou null", '
            '"sexo_paciente": "M, F ou null", "idade_paciente": "idade em anos ou null", '
            '"registro_profissional": "numero e sigla do CRM/CRO/CRMV/RMS de quem prescreveu ou null"}.'
        )
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": instrucao},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            }
        ]
        h = {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"}
        b = {"model": "gpt-4o-mini", "messages": messages}
        r = requests.post(
            "https://api.openai.com/v1/chat/completions",
            json=b, headers=h, timeout=30
        )
        r.raise_for_status()
        resultado = r.json()
        conteudo = resultado["choices"][0]["message"]["content"].strip()
        conteudo = re.sub(r"^```json|^```|```$", "", conteudo, flags=re.MULTILINE).strip()
        dados = json.loads(conteudo)
        for chave, valor in list(dados.items()):
            if isinstance(valor, str) and valor.strip().lower() == "null":
                dados[chave] = None
        return dados
    except Exception as e:
        print("ERRO ao extrair dados da receita:", e)
        return {}


def subir_foto_receita(image_bytes, number):
    if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
        return None
    try:
        timestamp = int(time.time())
        filename = f"{number}_{timestamp}.jpg"
        headers = {
            "apikey": SUPABASE_SERVICE_ROLE_KEY,
            "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
            "Content-Type": "image/jpeg",
        }
        r = requests.post(
            f"{SUPABASE_URL}/storage/v1/object/receitas/{filename}",
            headers=headers, data=image_bytes, timeout=30
        )
        if r.status_code in (200, 201):
            return f"{SUPABASE_URL}/storage/v1/object/public/receitas/{filename}"
        print("ERRO upload receita:", r.status_code, r.text)
        return None
    except Exception as e:
        print("ERRO ao subir foto da receita:", e)
        return None


def salvar_receita_pendente(number, dados_venda, dados_receita, foto_url):
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        return
    try:
        itens = produtos_da_venda(dados_venda)
        descricao_itens = formatar_lista_itens(itens) or dados_venda.get("produto")
        quantidade_total = sum(int(round(float(item.get("quantidade", 1)))) for item in itens) if itens else dados_venda.get("quantidade", 1)
        valor_total = (
            sum(float(item.get("quantidade", 1)) * float(item.get("valor_unitario", 0)) for item in itens)
            if itens else dados_venda.get("valor_unitario", 0)
        )

        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
            "Content-Type": "application/json",
        }
        body = {
            "cliente_telefone": number,
            "produto": descricao_itens,
            "quantidade": quantidade_total,
            "valor_unitario": round(valor_total, 2),
            "itens_json": itens,
            "nome_cliente": dados_venda.get("nome_cliente"),
            "endereco": dados_venda.get("endereco"),
            "forma_pagamento": dados_venda.get("forma_pagamento"),
            "foto_receita_url": foto_url,
            "data_receita_extraida": dados_receita.get("data_receita"),
            "nome_paciente": dados_receita.get("nome_paciente"),
            "sexo_paciente": dados_receita.get("sexo_paciente"),
            "idade_paciente": dados_receita.get("idade_paciente"),
            "registro_profissional": dados_receita.get("registro_profissional"),
            "status": "pendente",
            "pre_analise": montar_pre_analise(itens, dados_receita),
        }
        r = requests.post(f"{SUPABASE_URL}/rest/v1/receitas_pendentes", json=body, headers=headers, timeout=15)
        if r.status_code == 400 and "pre_analise" in r.text:
            # coluna ainda nao criada no banco: a receita nao pode se perder por isso
            body.pop("pre_analise")
            r = requests.post(f"{SUPABASE_URL}/rest/v1/receitas_pendentes", json=body, headers=headers, timeout=15)
        print("RECEITA PENDENTE SALVA:", r.status_code, r.text)
    except Exception as e:
        print("ERRO ao salvar receita pendente:", e)


def montar_pre_analise(itens, dados_receita):
    """Resumo da leitura automatica da foto, para AJUDAR o farmaceutico. Nunca aprova nada."""
    if not dados_receita:
        return "⚠️ A leitura automática falhou. Confira a foto por completo."
    if dados_receita.get("e_receita_medica") is False:
        return "⚠️ ATENÇÃO: a leitura automática NÃO reconheceu a foto como receita médica. Confira com cuidado."

    linhas = []
    lidos = dados_receita.get("medicamentos")
    lidos = [str(m) for m in lidos if m] if isinstance(lidos, list) else []
    texto_lido = catalogo_sem_acento(" ".join(lidos))
    for item in itens:
        nome = item.get("produto") or ""
        if not eh_controlado(nome):
            continue
        palavras = [p for p in re.findall(r"[a-z]{4,}", catalogo_sem_acento(nome))]
        achou = bool(palavras) and palavras[0] in texto_lido
        if not achou:
            linhas.append(f"⚠️ {nome}: não encontrei na receita")
        # compara so a concentracao (mg, mcg, ui, g); o volume do frasco (150ml) nao costuma vir na receita
        elif not {d for d in doses_do_texto(nome) if not d.endswith("ml")} <= doses_do_texto(" ; ".join(lidos)):
            linhas.append(f"⚠️ {nome}: o medicamento aparece na receita, mas a dosagem não bate ou não foi lida")
        else:
            linhas.append(f"✅ {nome}: aparece na receita")
    if lidos:
        linhas.append("📝 Lido na receita: " + "; ".join(lidos[:6]))

    data_txt = dados_receita.get("data_receita")
    try:
        dias = (datetime.now(pytz.timezone("America/Sao_Paulo")).date()
                - datetime.strptime(str(data_txt), "%d/%m/%Y").date()).days
        if dias < 0:
            linhas.append(f"⚠️ Data: {data_txt} (no futuro, confira)")
        else:
            linhas.append(f"{'✅' if dias <= 10 else '⚠️'} Data: {data_txt} (há {dias} dia(s){', confira a validade' if dias > 10 else ''})")
    except (TypeError, ValueError):
        linhas.append("⚠️ Data: não identificada")
    for campo, rotulo in (("nome_paciente", "Nome do paciente"), ("registro_profissional", "CRM/CRO"),
                          ("tem_assinatura", "Assinatura")):
        ok = bool(dados_receita.get(campo))
        linhas.append(f"{'✅' if ok else '⚠️'} {rotulo}: {'identificado(a)' if ok else 'não identificado(a)'}")
    pontos = sum(1 for linha in linhas if linha.startswith("⚠️"))
    titulo = f"⚠️ {pontos} ponto(s) de atenção" if pontos else "✅ Tudo confere na leitura automática"
    return titulo + "\n" + "\n".join(linhas)


def notificar_farmaceutico_receita_pendente(number, dados_venda, dados_receita=None):
    itens = produtos_da_venda(dados_venda)
    descricao = formatar_lista_itens(itens) or dados_venda.get("produto", "medicamento controlado")
    mensagem = (
        f"📋 Nova receita aguardando aprovação!\n"
        f"Pedido: {descricao}\n"
        f"Cliente: {number}\n\n"
        f"*Pré-análise automática* (só para ajudar, pode errar):\n"
        f"{montar_pre_analise(itens, dados_receita)}\n\n"
        f"A decisão é sua: acesse o VidaFarma, na aba Receitas Pendentes, para conferir a foto e aprovar ou recusar."
    )
    send(FARMACEUTICO_TESTE, mensagem)


def buscar_produto_complementar(produto_id):
    if not SUPABASE_URL or not SUPABASE_ANON_KEY or not produto_id:
        return None
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
        }
        params = f"produto_id=eq.{produto_id}&tipo=eq.complementar&select=produto_associado_id&limit=1"
        r = requests.get(f"{SUPABASE_URL}/rest/v1/produtos_associados?{params}", headers=headers, timeout=15)
        dados = r.json()
        if not dados:
            return None
        associado_id = dados[0].get("produto_associado_id")
        if not associado_id:
            return None
        params2 = f"id=eq.{associado_id}&select=nome,preco,preco_venda,descricao_completa&limit=1"
        r2 = requests.get(f"{SUPABASE_URL}/rest/v1/produtos?{params2}", headers=headers, timeout=15)
        produtos = r2.json()
        if not produtos:
            return None
        if not escolher_loja_para_produto(associado_id):
            return None  # sem estoque: nao oferece
        nome = catalogo_nome_exibicao(produtos[0])
        # preco real do cadastro (o mesmo do catalogo), nunca a tabela fixa estimada
        preco = float(produtos[0].get("preco_venda") or produtos[0].get("preco") or 0)
        if preco <= 0:
            return None
        return {"id": associado_id, "nome": nome, "preco": preco}
    except Exception as e:
        print("ERRO ao buscar produto complementar:", e)
        return None


def buscar_produto_por_nome(nome_produto):
    """Liga o nome falado pela Isabela (igual ao mostrado no catalogo, ex.:
    'ATORVASTATINA CALCICA 40MG C/30CPR REV CIMED') ao produto certo do banco."""
    if not SUPABASE_URL or not SUPABASE_ANON_KEY or not nome_produto:
        return None
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
        }
        nome_limpo = nome_produto.strip()
        if not nome_limpo:
            return None

        def norm(t):
            return " ".join(re.findall(r"[a-z0-9]+", catalogo_sem_acento(t)))

        alvo = norm(nome_limpo)
        palavras = [p for p in alvo.split() if len(p) >= 3][:2] or alvo.split()[:1]
        if not palavras:
            return None
        filtros = ",".join(f"nome.ilike.*{p}*" for p in palavras)
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/produtos",
            headers=headers,
            params={
                "and": f"({filtros})",
                "select": "id,nome,descricao_completa,fabricante",
                "limit": "60",
            },
            timeout=15,
        )
        dados = r.json()
        if not isinstance(dados, list) or not dados:
            print(f"AVISO: nenhum produto encontrado no banco para '{nome_produto}'")
            return None

        # 1) nome exibido pelo catalogo igual ao falado
        for p in dados:
            if norm(catalogo_nome_exibicao(p)) == alvo or norm(p.get("nome")) == alvo:
                return p["id"]
        # 2) o que mais se parece (palavras em comum)
        palavras_alvo = set(alvo.split())
        melhor, pontos = None, 0
        for p in dados:
            exibido = set(norm(catalogo_nome_exibicao(p)).split())
            ponto = len(palavras_alvo & exibido) - 0.1 * len(exibido - palavras_alvo)
            if ponto > pontos:
                melhor, pontos = p, ponto
        if melhor:
            return melhor["id"]
        return dados[0]["id"]
    except Exception as e:
        print("ERRO ao buscar produto por nome:", e)
        return None


def escolher_loja_para_produto(produto_id):
    if not SUPABASE_URL or not SUPABASE_ANON_KEY or not produto_id:
        return None
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
        }
        params = (
            f"produto_id=eq.{produto_id}&quantidade=gt.0"
            f"&select=unidade_id,quantidade,unidades(nome,ordem_prioridade)"
        )
        r = requests.get(f"{SUPABASE_URL}/rest/v1/estoque?{params}", headers=headers, timeout=15)
        dados = r.json()
        if not dados:
            print(f"AVISO: nenhuma loja com estoque disponivel para produto_id={produto_id}")
            return None

        def chave_prioridade(item):
            unidade = item.get("unidades") or {}
            valor = unidade.get("ordem_prioridade")
            return valor if valor is not None else 999

        dados.sort(key=chave_prioridade)
        escolhido = dados[0]
        nome_loja = (escolhido.get("unidades") or {}).get("nome", "desconhecida")
        print(f"LOJA ESCOLHIDA para produto_id={produto_id}: {nome_loja}")
        return escolhido["unidade_id"]
    except Exception as e:
        print("ERRO ao escolher loja para produto:", e)
        return None


def registrar_venda(number, produto, quantidade, valor_unitario, unidade_id=None, produto_id=None):
    if numero_e_teste(number):
        print(f"[MODO TESTE] Venda NAO gravada (numero de teste {number}): produto={produto}, qtd={quantidade}")
        return
    if numero_e_teste_sem_baixa(number):
        print(f"[MODO TESTE] Venda NAO gravada, estoque preservado (testador {number}): produto={produto}, qtd={quantidade}")
        return
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        return
    try:
        quantidade_num = float(quantidade or 1)
        valor_unitario = float(valor_unitario or 0)
        valor_total = round(quantidade_num * valor_unitario, 2)

        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
            "Content-Type": "application/json",
        }
        body = {
            "produto_nome_texto": produto,
            "quantidade": int(round(quantidade_num)),
            "valor_unitario": valor_unitario,
            "valor_total": valor_total,
            "origem": "whatsapp",
            "cliente_telefone": number,
        }
        if unidade_id:
            body["unidade_id"] = unidade_id
        if produto_id:
            body["produto_id"] = produto_id

        r = requests.post(f"{SUPABASE_URL}/rest/v1/vendas", json=body, headers=headers, timeout=15)
        print("VENDA REGISTRADA:", r.status_code, r.text)
    except Exception as e:
        print("ERRO ao registrar venda:", e)


def criar_pedido(number, dados_venda, unidade_id=None):
    if numero_e_teste(number):
        print(f"[MODO TESTE] Pedido NAO gravado (numero de teste {number})")
        return
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        return
    try:
        quantidade_num = int(round(float(dados_venda.get("quantidade") or 1)))
        valor_unitario = float(dados_venda.get("valor_unitario") or 0)
        valor_total = round(quantidade_num * valor_unitario, 2)
        produto_nome = dados_venda.get("produto")

        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
            "Content-Type": "application/json",
        }
        body = {
            "cliente_telefone": number,
            "itens": [{"qtd": quantidade_num, "produto": produto_nome}],
            "valor_total": valor_total,
            "forma_pagamento": dados_venda.get("forma_pagamento"),
            "status": "pendente",
            "nome_cliente": dados_venda.get("nome_cliente"),
            "endereco": dados_venda.get("endereco"),
        }
        if unidade_id:
            body["unidade_id"] = unidade_id

        r = requests.post(f"{SUPABASE_URL}/rest/v1/pedidos", json=body, headers=headers, timeout=15)
        print("PEDIDO CRIADO:", r.status_code, r.text)
    except Exception as e:
        print("ERRO ao criar pedido:", e)


def criar_pedido_com_itens(number, nome_cliente, endereco, forma_pagamento, itens, valor_total, unidade_id=None):
    if numero_e_teste(number) and not numero_e_teste_sem_baixa(number):
        print(f"[MODO TESTE] Pedido NAO gravado (numero de teste {number})")
        return
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        return
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
            "Content-Type": "application/json",
        }
        body = {
            "cliente_telefone": number,
            "itens": itens,
            "valor_total": valor_total,
            "forma_pagamento": forma_pagamento,
            "status": "pendente",
            "nome_cliente": nome_cliente,
            "endereco": endereco,
        }
        if unidade_id:
            body["unidade_id"] = unidade_id

        r = requests.post(f"{SUPABASE_URL}/rest/v1/pedidos", json=body, headers=headers, timeout=15)
        print("PEDIDO CRIADO (com itens):", r.status_code, r.text)
    except Exception as e:
        print("ERRO ao criar pedido com itens:", e)


def formatar_hora_br(iso_str):
    try:
        texto = iso_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(texto)
        dt_sp = dt.astimezone(pytz.timezone("America/Sao_Paulo"))
        return dt_sp.strftime("%H:%M")
    except Exception:
        return ""


MAPA_STATUS_ENTREGA = {
    "pendente": "seu pedido esta pendente, ainda vai ser preparado",
    "em_preparo": "seu pedido esta sendo preparado",
    "em_entrega": "seu pedido ja saiu para entrega! Deve chegar em breve",
    "entregue": "seu pedido ja foi entregue",
    "nao_encontrado": "nosso motoboy tentou entregar mas não conseguiu te encontrar no endereço informado",
    "devolvido": "o pedido foi devolvido",
    "cancelado": "o pedido foi cancelado",
}


def consultar_status_entrega(number):
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        return "No momento não consigo consultar o status da sua entrega. Tente novamente em instantes."
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
        }
        params = f"cliente_telefone=eq.{number}&order=criado_em.desc&limit=1"
        r = requests.get(f"{SUPABASE_URL}/rest/v1/pedidos?{params}", headers=headers, timeout=15)
        dados = r.json()

        if not dados:
            return "Nao encontrei nenhum pedido recente no seu numero. Posso te ajudar com um novo pedido?"

        pedido = dados[0]
        status = pedido.get("status")
        entregue_em = pedido.get("entregue_em")
        texto_status = MAPA_STATUS_ENTREGA.get(status, "não consegui identificar o status do seu pedido no momento")

        if status == "entregue" and entregue_em:
            hora = formatar_hora_br(entregue_em)
            if hora:
                return f"Oi! {texto_status}, as {hora}. Precisa de mais alguma coisa? 😊"

        return f"Oi! {texto_status}. Qualquer novidade, te aviso por aqui! 😊"

    except Exception as e:
        print("ERRO ao consultar status de entrega:", e)
        return "Tive um probleminha para consultar o status agora. Pode tentar de novo em instantes?"


def verificar_seguimentos():
    while True:
        try:
            agora = datetime.now(pytz.timezone("America/Sao_Paulo"))
            for number in list(ultima_mensagem_cliente.keys()):
                if transferido.get(number):
                    continue
                if encerrado.get(number):
                    continue

                ultima = ultima_mensagem_cliente.get(number)
                if not ultima:
                    continue

                decorridos_min = (agora - ultima).total_seconds() / 60
                enviados = estagios_enviados.setdefault(number, set())

                for nome_estagio, minutos, mensagem in ESTAGIOS_FOLLOWUP:
                    if decorridos_min >= minutos and nome_estagio not in enviados:
                        send(number, mensagem)
                        seguimento_id = registrar_seguimento(number, nome_estagio, mensagem)
                        if seguimento_id:
                            seguimento_pendente_id[number] = seguimento_id
                        enviados.add(nome_estagio)
                        print(f"[FOLLOWUP] Estagio {nome_estagio} enviado para {number}")
        except Exception as e:
            print("ERRO no verificador de seguimentos:", e)

        time.sleep(30)


DIAS_ANTECEDENCIAS_LEMBRETES = [5, 3]


def buscar_vendas_uso_continuo():
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        print("[DEBUG LEMBRETE] SUPABASE_URL ou SUPABASE_ANON_KEY nao configurados")
        return []
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
        }
        params = (
            "select=id,cliente_telefone,produto_id,data_venda,quantidade,"
            "produtos!inner(nome,uso_continuo,dias_duracao_estimados)"
            "&produtos.uso_continuo=eq.true"
        )
        r = requests.get(f"{SUPABASE_URL}/rest/v1/vendas?{params}", headers=headers, timeout=15)
        print(f"[DEBUG LEMBRETE] Status da consulta: {r.status_code}")
        print(f"[DEBUG LEMBRETE] Resposta: {r.text[:1000]}")
        dados = r.json()
        if isinstance(dados, list):
            return dados
        return []
    except Exception as e:
        print("ERRO ao buscar vendas de uso continuo:", e)
        return []


def ja_foi_lembrado(venda_id, estagio):
    if not SUPABASE_URL or not SUPABASE_ANON_KEY or not venda_id:
        return True
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
        }
        params = f"venda_id=eq.{venda_id}&estagio=eq.{estagio}&select=id&limit=1"
        r = requests.get(f"{SUPABASE_URL}/rest/v1/lembretes_recompra?{params}", headers=headers, timeout=15)
        dados = r.json()
        return bool(dados)
    except Exception as e:
        print("ERRO ao verificar lembrete existente:", e)
        return True


def registrar_lembrete_enviado(cliente_telefone, produto_id, venda_id, estagio):
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        return
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
            "Content-Type": "application/json",
        }
        body = {
            "cliente_telefone": cliente_telefone,
            "produto_id": produto_id,
            "venda_id": venda_id,
            "estagio": estagio,
        }
        requests.post(f"{SUPABASE_URL}/rest/v1/lembretes_recompra", json=body, headers=headers, timeout=15)
    except Exception as e:
        print("ERRO ao registrar lembrete de recompra:", e)


def verificar_lembretes_recompra():
    while True:
        try:
            hoje = datetime.now(pytz.timezone("America/Sao_Paulo")).date()
            print(f"[DEBUG LEMBRETE] Verificacao iniciada. Hoje: {hoje}")
            vendas = buscar_vendas_uso_continuo()
            print(f"[DEBUG LEMBRETE] Vendas encontradas: {len(vendas)}")

            for venda in vendas:
                produto_info = venda.get("produtos") or {}
                dias_duracao_base = produto_info.get("dias_duracao_estimados")
                print(f"[DEBUG LEMBRETE] Venda {venda.get('id')} - produto: {produto_info.get('nome')} - dias_duracao_base: {dias_duracao_base}")
                if not dias_duracao_base:
                    continue

                data_venda_str = venda.get("data_venda", "")
                try:
                    data_venda = datetime.fromisoformat(data_venda_str.replace("Z", "+00:00"))
                except Exception:
                    continue

                quantidade_comprada = venda.get("quantidade") or 1
                dias_duracao = int(dias_duracao_base) * int(quantidade_comprada)

                data_venda_sp = data_venda.astimezone(pytz.timezone("America/Sao_Paulo")).date()
                data_prevista_recompra = data_venda_sp + timedelta(days=dias_duracao)

                cliente_telefone = venda.get("cliente_telefone")
                produto_id = venda.get("produto_id")
                nome_produto = produto_info.get("nome", "seu medicamento")
                venda_id = venda.get("id")

                if not cliente_telefone:
                    continue

                for antecedencia in DIAS_ANTECEDENCIAS_LEMBRETES:
                    estagio = f"{antecedencia}dias"
                    data_envio_lembrete = data_prevista_recompra - timedelta(days=antecedencia)

                    if hoje != data_envio_lembrete:
                        continue

                    if ja_foi_lembrado(venda_id, estagio):
                        continue

                    mensagem = (
                        f"Oi! Passando para lembrar que seu {nome_produto} deve estar acabando em "
                        f"{antecedencia} dias. Quer que eu já separe uma nova caixa para você? 😊"
                    )
                    send(cliente_telefone, mensagem)
                    registrar_lembrete_enviado(cliente_telefone, produto_id, venda_id, estagio)
                    print(f"[LEMBRETE RECOMPRA] Estagio {estagio} enviado para {cliente_telefone} - {nome_produto}")

        except Exception as e:
            print("ERRO no verificador de lembretes de recompra:", e)

        time.sleep(6 * 60 * 60)


def buscar_reaberturas_pendentes():
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        return []
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
        }
        agora_iso = datetime.now(pytz.utc).isoformat()
        params = {
            "processada": "eq.false",
            "reabre_em": f"lte.{agora_iso}",
            "select": "id,conversa_id,cliente_telefone",
        }
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/reaberturas_agendadas",
            headers=headers, params=params, timeout=15
        )
        print(f"BUSCAR REABERTURAS PENDENTES STATUS:{r.status_code} BODY:{r.text[:300]}")
        dados = r.json()
        if isinstance(dados, list):
            return dados
        return []
    except Exception as e:
        print("ERRO ao buscar reaberturas pendentes:", e)
        return []


def reabrir_conversa(conversa_id):
    if not SUPABASE_URL or not SUPABASE_ANON_KEY or not conversa_id:
        return False
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
            "Content-Type": "application/json",
        }
        body = {
            "atendimento_encerrado": False,
            "atendimento_assumido_em": None,
            "aguardando_cliente": False,
            "atendente_id": None,
        }
        r = requests.patch(
            f"{SUPABASE_URL}/rest/v1/conversas?id=eq.{conversa_id}",
            json=body, headers=headers, timeout=15
        )
        print(f"REABRIR CONVERSA {conversa_id} STATUS:{r.status_code}")
        return r.status_code in (200, 204)
    except Exception as e:
        print("ERRO ao reabrir conversa:", e)
        return False


def marcar_reabertura_processada(reabertura_id):
    if not SUPABASE_URL or not SUPABASE_ANON_KEY or not reabertura_id:
        return
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
            "Content-Type": "application/json",
        }
        requests.patch(
            f"{SUPABASE_URL}/rest/v1/reaberturas_agendadas?id=eq.{reabertura_id}",
            json={"processada": True}, headers=headers, timeout=15
        )
    except Exception as e:
        print("ERRO ao marcar reabertura como processada:", e)


def verificar_reaberturas_agendadas():
    while True:
        try:
            pendentes = buscar_reaberturas_pendentes()
            for item in pendentes:
                conversa_id = item.get("conversa_id")
                reabertura_id = item.get("id")
                sucesso = reabrir_conversa(conversa_id)
                if sucesso:
                    marcar_reabertura_processada(reabertura_id)
                    print(f"[REABERTURA] Conversa {conversa_id} reaberta com sucesso")
        except Exception as e:
            print("ERRO no verificador de reaberturas agendadas:", e)

        time.sleep(60)


@app.route("/aprovar-receita", methods=["POST", "OPTIONS"])
def aprovar_receita_endpoint():
    if request.method == "OPTIONS":
        resp = make_response()
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        return resp

    def com_cors(resposta_json, status=200):
        resp = jsonify(resposta_json)
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.status_code = status
        return resp

    try:
        data = request.json or {}
        receita_id = data.get("id")
        if not receita_id:
            return com_cors({"erro": "id da receita e obrigatorio"}, 400)

        if not SUPABASE_URL or not SUPABASE_ANON_KEY:
            return com_cors({"erro": "Supabase nao configurado"}, 500)

        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
        }
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/receitas_pendentes?id=eq.{receita_id}&select=*",
            headers=headers, timeout=15
        )
        registros = r.json()
        if not registros:
            return com_cors({"erro": "receita nao encontrada"}, 404)

        if receita_id in receitas_aprovadas:
            print(f"[RECEITA] aprovacao repetida ignorada: {receita_id}")
            return com_cors({"ok": True})
        receitas_aprovadas.add(receita_id)

        receita = registros[0]
        number = receita.get("cliente_telefone")
        carregar_memoria(number)

        itens = receita.get("itens_json")
        if not isinstance(itens, list) or not itens:
            itens = [{
                "produto": receita.get("produto"),
                "quantidade": receita.get("quantidade", 1),
                "valor_unitario": receita.get("valor_unitario", 0),
            }]

        nome_cliente = receita.get("nome_cliente")
        endereco = receita.get("endereco")
        forma_pagamento = receita.get("forma_pagamento")

        itens_pedido = []
        valor_total_pedido = 0.0
        unidade_id_escolhida = None

        for item in itens:
            produto_id_item = buscar_produto_por_nome(item.get("produto"))
            unidade_id_item = escolher_loja_para_produto(produto_id_item) if produto_id_item else None
            if unidade_id_escolhida is None:
                unidade_id_escolhida = unidade_id_item

            qtd = item.get("quantidade", 1)
            valor_unit = item.get("valor_unitario", 0)

            registrar_venda(
                number,
                item.get("produto"),
                qtd,
                valor_unit,
                unidade_id=unidade_id_item,
                produto_id=produto_id_item,
            )
            itens_pedido.append({"qtd": int(round(float(qtd))), "produto": item.get("produto")})
            valor_total_pedido += float(qtd) * float(valor_unit)

        eh_retirada = pedido_retirada.pop(number, False)
        itens_pedido, valor_total_pedido = aplicar_taxa_entrega(
            itens_pedido, valor_total_pedido, eh_retirada=eh_retirada
        )

        criar_pedido_com_itens(
            number,
            nome_cliente=nome_cliente,
            endereco=endereco,
            forma_pagamento=forma_pagamento,
            itens=itens_pedido,
            valor_total=round(valor_total_pedido, 2),
            unidade_id=unidade_id_escolhida,
        )

        mensagem_aprovado = (
            "Tudo certo! Sua entrega já está sendo providenciada. 😊\n"
            "Só não esqueça de ter a receita original em mãos na hora da entrega.\n\n"
            "Foi um prazer te atender!\n\n"
            "Que tal deixar uma avaliação para nos ajudar a melhorar?\n"
            "⭐ Farmácia Saúde e Vida: https://search.google.com/local/writereview?placeid=ChIJAQBsTgC5rgARK0oiw3CQOpg\n\n"
            "Obrigada pela preferência! Volte sempre. 💙"
        )
        if eh_retirada:
            mensagem_aprovado = mensagem_aprovado.replace(
                "Sua entrega já está sendo providenciada.", "Seu pedido foi aprovado e já pode ser retirado na farmácia."
            ).replace("na hora da entrega", "na hora da retirada")
        send(number, mensagem_aprovado)
        registrar_conversa(number, "[Receita aprovada pelo farmaceutico]", mensagem_aprovado)
        encerrado[number] = True

        return com_cors({"ok": True})
    except Exception as e:
        print("ERRO ao aprovar receita:", e)
        receitas_aprovadas.discard((request.json or {}).get("id"))
        return com_cors({"erro": str(e)}, 500)


@app.route("/recusar-receita", methods=["POST", "OPTIONS"])
def recusar_receita_endpoint():
    if request.method == "OPTIONS":
        resp = make_response()
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        return resp

    def com_cors(resposta_json, status=200):
        resp = jsonify(resposta_json)
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.status_code = status
        return resp

    try:
        data = request.json or {}
        receita_id = data.get("id")
        motivo = (data.get("motivo") or "").strip()

        if not receita_id:
            return com_cors({"erro": "id da receita e obrigatorio"}, 400)

        if not SUPABASE_URL or not SUPABASE_ANON_KEY:
            return com_cors({"erro": "Supabase nao configurado"}, 500)

        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
        }
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/receitas_pendentes?id=eq.{receita_id}&select=*",
            headers=headers, timeout=15
        )
        registros = r.json()
        if not registros:
            return com_cors({"erro": "receita nao encontrada"}, 404)

        receita = registros[0]
        number = receita.get("cliente_telefone")
        motivo_texto = motivo or receita.get("motivo_recusa") or "não foi possível confirmar a validade da receita enviada"

        mensagem_recusa = (
            "Poxa, sua receita não foi aprovada pelo nosso farmacêutico responsável.\n"
            f"Motivo: {motivo_texto}\n\n"
            "Se puder, envie uma nova foto da receita (bem legível e completa) que a gente "
            "reavalia com prazer! Qualquer dúvida, é só chamar. 💙"
        )
        send(number, mensagem_recusa)
        registrar_conversa(number, "[Receita recusada pelo farmaceutico]", mensagem_recusa)

        itens_reconstruidos = receita.get("itens_json")
        if not isinstance(itens_reconstruidos, list) or not itens_reconstruidos:
            itens_reconstruidos = [{
                "produto": receita.get("produto"),
                "quantidade": receita.get("quantidade", 1),
                "valor_unitario": receita.get("valor_unitario", 0),
            }]

        aguardando_receita[number] = {
            "produtos": itens_reconstruidos,
            "nome_cliente": receita.get("nome_cliente"),
            "endereco": receita.get("endereco"),
            "forma_pagamento": receita.get("forma_pagamento"),
        }

        return com_cors({"ok": True})
    except Exception as e:
        print("ERRO ao recusar receita:", e)
        return com_cors({"erro": str(e)}, 500)


@app.route("/responder-atendimento", methods=["POST", "OPTIONS"])
def responder_atendimento_endpoint():
    if request.method == "OPTIONS":
        resp = make_response()
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        return resp

    def com_cors(resposta_json, status=200):
        resp = jsonify(resposta_json)
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.status_code = status
        return resp

    try:
        data = request.json or {}
        telefone = data.get("telefone")
        mensagem = data.get("mensagem")
        conversa_id = data.get("conversa_id")

        if not telefone or not mensagem:
            return com_cors({"erro": "telefone e mensagem sao obrigatorios"}, 400)

        send(telefone, mensagem)

        if conversa_id:
            conversa_ativa_id[telefone] = conversa_id
            inserir_mensagem_atendimento(conversa_id, "atendente", mensagem)

        return com_cors({"ok": True})
    except Exception as e:
        print("ERRO ao responder atendimento:", e)
        return com_cors({"erro": str(e)}, 500)


@app.route("/criar-acesso", methods=["POST", "OPTIONS"])
def criar_acesso_endpoint():
    if request.method == "OPTIONS":
        resp = make_response()
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        return resp

    def com_cors(resposta_json, status=200):
        resp = jsonify(resposta_json)
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.status_code = status
        return resp

    try:
        data = request.json or {}
        nome = (data.get("nome") or "").strip()
        email = (data.get("email") or "").strip()
        senha = data.get("senha") or ""
        papel = data.get("papel")
        atendente_id = data.get("atendente_id")

        if not nome or not email or not senha or papel not in ("henrique", "atendente", "separador"):
            return com_cors({"erro": "Preencha nome, e-mail, senha e papel corretamente"}, 400)

        if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
            return com_cors({"erro": "Service role key nao configurada no servidor"}, 500)

        headers_admin = {
            "apikey": SUPABASE_SERVICE_ROLE_KEY,
            "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
            "Content-Type": "application/json",
        }

        r = requests.post(
            f"{SUPABASE_URL}/auth/v1/admin/users",
            json={"email": email, "password": senha, "email_confirm": True},
            headers=headers_admin, timeout=20,
        )

        if r.status_code not in (200, 201):
            print("ERRO ao criar usuario auth:", r.status_code, r.text)
            return com_cors({"erro": "Nao foi possivel criar o login (e-mail ja existe ou senha fraca)"}, 400)

        usuario = r.json()
        user_id = usuario.get("id")

        body_perfil = {"user_id": user_id, "nome": nome, "email": email, "papel": papel}
        if atendente_id:
            body_perfil["atendente_id"] = atendente_id

        r2 = requests.post(
            f"{SUPABASE_URL}/rest/v1/perfis", json=body_perfil, headers=headers_admin, timeout=15
        )

        if r2.status_code not in (200, 201):
            print("ERRO ao criar perfil:", r2.status_code, r2.text)
            requests.delete(f"{SUPABASE_URL}/auth/v1/admin/users/{user_id}", headers=headers_admin, timeout=15)
            return com_cors({"erro": "Login criado, mas houve erro ao salvar o perfil. Tente novamente."}, 500)

        return com_cors({"ok": True})
    except Exception as e:
        print("ERRO ao criar acesso:", e)
        return com_cors({"erro": str(e)}, 500)


@app.route("/excluir-acesso", methods=["POST", "OPTIONS"])
def excluir_acesso_endpoint():
    if request.method == "OPTIONS":
        resp = make_response()
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        return resp

    def com_cors(resposta_json, status=200):
        resp = jsonify(resposta_json)
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.status_code = status
        return resp

    try:
        data = request.json or {}
        user_id = data.get("user_id")
        if not user_id:
            return com_cors({"erro": "user_id e obrigatorio"}, 400)

        if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
            return com_cors({"erro": "Service role key nao configurada no servidor"}, 500)

        headers_admin = {
            "apikey": SUPABASE_SERVICE_ROLE_KEY,
            "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
        }
        r = requests.delete(f"{SUPABASE_URL}/auth/v1/admin/users/{user_id}", headers=headers_admin, timeout=20)

        if r.status_code not in (200, 204):
            print("ERRO ao excluir usuario auth:", r.status_code, r.text)
            return com_cors({"erro": "Nao foi possivel excluir o login"}, 400)

        return com_cors({"ok": True})
    except Exception as e:
        print("ERRO ao excluir acesso:", e)
        return com_cors({"erro": str(e)}, 500)


@app.route("/assumir-conversa", methods=["POST", "OPTIONS"])
def assumir_conversa_endpoint():
    if request.method == "OPTIONS":
        resp = make_response()
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        return resp

    def com_cors(resposta_json, status=200):
        resp = jsonify(resposta_json)
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.status_code = status
        return resp

    try:
        data = request.json or {}
        telefone = data.get("telefone")

        if not telefone:
            return com_cors({"erro": "telefone e obrigatorio"}, 400)

        transferido[telefone] = True
        conversa_id_criada = registrar_conversa(
            telefone, "[Conversa assumida manualmente]", "",
            transferida=True,
            motivo="Assumida manualmente por atendente",
            retornar_id=True,
        )
        if conversa_id_criada:
            conversa_ativa_id[telefone] = conversa_id_criada

        print(f"CONVERSA ASSUMIDA MANUALMENTE (via painel): {telefone}")

        return com_cors({"ok": True, "conversa_id": conversa_id_criada})
    except Exception as e:
        print("ERRO ao assumir conversa manualmente:", e)
        return com_cors({"erro": str(e)}, 500)


@app.route("/pedir-avaliacao", methods=["POST", "OPTIONS"])
def pedir_avaliacao_endpoint():
    if request.method == "OPTIONS":
        resp = make_response()
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        return resp

    def com_cors(resposta_json, status=200):
        resp = jsonify(resposta_json)
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.status_code = status
        return resp

    try:
        data = request.json or {}
        telefone = data.get("telefone")
        conversa_id = data.get("conversa_id")

        if not telefone or not conversa_id:
            return com_cors({"erro": "telefone e conversa_id sao obrigatorios"}, 400)

        aguardando_avaliacao[telefone] = conversa_id

        transferido[telefone] = False
        conversa_ativa_id.pop(telefone, None)
        encerrado[telefone] = True

        mensagem = (
            "Antes de encerrarmos, que nota de 1 a 5 você dá para o atendimento que "
            "acabou de receber? Basta responder com um número. 😊"
        )
        send(telefone, mensagem)

        return com_cors({"ok": True})
    except Exception as e:
        print("ERRO ao pedir avaliacao:", e)
        return com_cors({"erro": str(e)}, 500)


def retomar_atendimento_com_ia(number):
    if number not in historico:
        return

    instrucao = (
        SYSTEM_PROMPT
        + " O atendimento acabou de ser devolvido para voce depois de uma negociacao com um"
        + " atendente humano (veja a mensagem de sistema mais recente no historico, com o resumo"
        + " do que foi combinado - por exemplo, um desconto aceito). Continue o atendimento a"
        + " partir dai, seguindo o FLUXO DE PEDIDO OBRIGATORIO, considerando o que foi combinado."
        + " Nao se apresente novamente e nao peca informacoes que ja tenham sido informadas antes"
        + " nesta conversa."
    )

    valor_negociado_reforco = precos_negociados.get(number)
    if valor_negociado_reforco:
        instrucao += (
            f" IMPORTANTE: o valor combinado com o cliente para este produto foi EXATAMENTE "
            f"R$ {valor_negociado_reforco:.2f} - use esse valor, nao o preco de tabela, na sua "
            "mensagem e no fechamento do pedido."
        )

    messages = [{"role": "system", "content": instrucao}] + historico[number][-12:]

    h = {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"}
    b = {"model": "gpt-4o-mini", "messages": messages}

    try:
        r = requests.post(
            "https://api.openai.com/v1/chat/completions",
            json=b, headers=h, timeout=30
        )
        r.raise_for_status()
        resultado = r.json()

        if not resultado.get("choices"):
            return

        reply = resultado["choices"][0]["message"]["content"]

        if contem_marcador_de_controle(reply):
            print(f"[AVISO] retomar_atendimento_com_ia gerou um marcador de controle em vez de mensagem pro cliente: {reply!r}")
            reply = "Perfeito! Posso confirmar os dados do seu pedido pra gente finalizar? 😊"

        historico[number].append({"role": "assistant", "content": reply})
        send(number, reply)

        descricao_retomada = "[Retomado apos negociacao com atendente humano]"
        if valor_negociado_reforco:
            descricao_retomada = f"[Retomado apos negociacao - valor combinado: R$ {valor_negociado_reforco:.2f}]"
        registrar_conversa(number, descricao_retomada, reply)

    except Exception as e:
        print("ERRO ao retomar atendimento com a IA:", e)


@app.route("/voltar-para-ia", methods=["POST", "OPTIONS"])
def voltar_para_ia_endpoint():
    if request.method == "OPTIONS":
        resp = make_response()
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        return resp

    def com_cors(resposta_json, status=200):
        resp = jsonify(resposta_json)
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.status_code = status
        return resp

    try:
        data = request.json or {}
        telefone = data.get("telefone")
        conversa_id = data.get("conversa_id")
        resumo = (data.get("resumo") or "").strip()
        valor_negociado_bruto = data.get("valor_negociado")

        if not telefone:
            return com_cors({"erro": "telefone e obrigatorio"}, 400)

        carregar_memoria(telefone)
        if telefone not in historico:
            historico[telefone] = []

        valor_negociado = None
        if valor_negociado_bruto not in (None, ""):
            try:
                valor_negociado = float(valor_negociado_bruto)
                if valor_negociado > 0:
                    precos_negociados[telefone] = valor_negociado
            except (TypeError, ValueError):
                print(f"[VOLTAR PARA IA] valor_negociado invalido recebido: {valor_negociado_bruto!r}")

        if resumo or valor_negociado:
            partes_resumo_sistema = []
            if resumo:
                partes_resumo_sistema.append(f'o resultado foi: "{resumo}"')
            if valor_negociado:
                partes_resumo_sistema.append(
                    f"o valor combinado para o produto foi EXATAMENTE R$ {valor_negociado:.2f} "
                    "(em vez do preco de tabela)"
                )
            historico[telefone].append({
                "role": "system",
                "content": (
                    "O atendente humano conversou com o cliente e " + "; ".join(partes_resumo_sistema) + ". "
                    "Continue o atendimento a partir daqui, seguindo o FLUXO DE PEDIDO OBRIGATORIO, "
                    "considerando esse resultado. Se o nome do cliente ja tiver sido informado nesta "
                    "conversa, NAO peca de novo."
                )
            })

        transferido[telefone] = False
        mensagens_farmaceutico[telefone] = []
        conversa_ativa_id.pop(telefone, None)

        if conversa_id and SUPABASE_URL and SUPABASE_ANON_KEY:
            headers = {
                "apikey": SUPABASE_ANON_KEY,
                "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
                "Content-Type": "application/json",
            }
            body = {
                "atendimento_encerrado": True,
                "atendimento_encerrado_em": datetime.now(pytz.utc).isoformat(),
            }
            requests.patch(
                f"{SUPABASE_URL}/rest/v1/conversas?id=eq.{conversa_id}",
                json=body, headers=headers, timeout=15
            )

        retomar_atendimento_com_ia(telefone)

        return com_cors({"ok": True})
    except Exception as e:
        print("ERRO ao voltar atendimento para a IA:", e)
        return com_cors({"erro": str(e)}, 500)


@app.route("/webhook", methods=["POST"])
def webhook():
    global ultimo_cliente_transferido
    data = request.json
    print("PAYLOAD COMPLETO:", data)
    try:
        msg = data.get("message", {})
        chat = data.get("chat", {})

        is_from_me = msg.get("wasSentByApi") or msg.get("fromMe")

        if is_from_me:
            number = limpar_numero(msg.get("chatid"))
            if not number:
                number = limpar_numero(chat.get("wa_chatid"))

            texto_fromme = extrair_texto(msg) or ""
            carregar_memoria(number)

            if "/voltarbot" in texto_fromme.lower():
                if number:
                    resumo_lista = mensagens_farmaceutico.get(number, [])
                    resumo_inline = extrair_resumo_apos_comando(texto_fromme)
                    partes_resumo = []
                    if resumo_lista:
                        partes_resumo.append(" ".join(resumo_lista))
                    if resumo_inline:
                        partes_resumo.append(resumo_inline)
                    resumo_texto = " ".join(partes_resumo).strip()
                    if resumo_texto:
                        if number not in historico:
                            historico[number] = []
                        historico[number].append({
                            "role": "system",
                            "content": (
                                f"O farmaceutico orientou o cliente da seguinte forma: \"{resumo_texto}\". "
                                "Continue o atendimento a partir daqui, seguindo o FLUXO DE PEDIDO OBRIGATORIO "
                                "considerando esse produto recomendado, sem perguntar novamente qual e o sintoma."
                            )
                        })
                    mensagens_farmaceutico[number] = []
                    transferido[number] = False
                    print(f"CONVERSA DEVOLVIDA PARA ISABELA: {number} | RESUMO: {resumo_texto}")
                    if resumo_texto:
                        oferecer_produto_proativamente(number)
            elif "/assumir" in texto_fromme.lower():
                if number:
                    transferido[number] = True
                    conversa_id_criada = registrar_conversa(
                        number, "[Conversa assumida manualmente]", "",
                        transferida=True,
                        motivo="Assumida manualmente por atendente",
                        retornar_id=True,
                    )
                    if conversa_id_criada:
                        conversa_ativa_id[number] = conversa_id_criada
                    print(f"CONVERSA ASSUMIDA MANUALMENTE: {number}")
            else:
                if number and transferido.get(number) and texto_fromme.strip():
                    mensagens_farmaceutico.setdefault(number, []).append(texto_fromme.strip())
                    print(f"MENSAGEM DO FARMACEUTICO GUARDADA: {number} -> {texto_fromme.strip()}")

            return "ok", 200

        number = limpar_numero(chat.get("wa_chatid"))
        if not number:
            number = limpar_numero(msg.get("chatid"))
        if not number:
            number = limpar_numero(msg.get("sender_pn"))

        if numero_e_farmaceutico_teste(number):
            texto_farmaceutico = extrair_texto(msg) or ""
            alvo = ultimo_cliente_transferido
            carregar_memoria(alvo)

            if "/voltarbot" in texto_farmaceutico.lower():
                if alvo:
                    resumo_lista = mensagens_farmaceutico.get(alvo, [])
                    resumo_inline = extrair_resumo_apos_comando(texto_farmaceutico)
                    partes_resumo = []
                    if resumo_lista:
                        partes_resumo.append(" ".join(resumo_lista))
                    if resumo_inline:
                        partes_resumo.append(resumo_inline)
                    resumo_texto = " ".join(partes_resumo).strip()
                    if resumo_texto:
                        if alvo not in historico:
                            historico[alvo] = []
                        historico[alvo].append({
                            "role": "system",
                            "content": (
                                f"O farmaceutico orientou o cliente da seguinte forma: \"{resumo_texto}\". "
                                "Continue o atendimento a partir daqui, seguindo o FLUXO DE PEDIDO OBRIGATORIO "
                                "considerando esse produto recomendado, sem perguntar novamente qual e o sintoma."
                            )
                        })
                    mensagens_farmaceutico[alvo] = []
                    transferido[alvo] = False
                    print(f"[TESTE] CONVERSA DEVOLVIDA PARA ISABELA: {alvo} | RESUMO: {resumo_texto}")
                    if resumo_texto:
                        oferecer_produto_proativamente(alvo)
            else:
                if alvo and transferido.get(alvo) and texto_farmaceutico.strip():
                    mensagens_farmaceutico.setdefault(alvo, []).append(texto_farmaceutico.strip())
                    print(f"[TESTE] MENSAGEM DO FARMACEUTICO GUARDADA PARA {alvo}: {texto_farmaceutico.strip()}")

            return "ok", 200

        message_id = msg.get("id", "")
        if message_id in mensagens_processadas:
            return "ok", 200
        if message_id:
            mensagens_processadas.add(message_id)
            if len(mensagens_processadas) > 10000:
                mensagens_processadas.clear()

        carregar_memoria(number)

        if number in aguardando_avaliacao:
            texto_avaliacao = (extrair_texto(msg) or "").strip()
            if texto_avaliacao in ("1", "2", "3", "4", "5"):
                conversa_id = aguardando_avaliacao.pop(number)
                salvar_nota_avaliacao(conversa_id, int(texto_avaliacao))
                mensagem_obrigado = "Muito obrigada pela sua avaliação! Isso nos ajuda muito a melhorar. 💙"
                send(number, mensagem_obrigado)
                return "ok", 200

        conversa_id_atual = conversa_ativa_id.get(number)
        esta_transferido = bool(number and transferido.get(number))

        # Se a memoria diz "com humano" mas o banco ja nao tem conversa aberta
        # (encerrada pelo painel ou direto no banco), libera a Isabela.
        if esta_transferido and conversa_humana_continua_aberta(number) is False:
            print(f"[LIBERADO] {number}: conversa humana ja encerrada no banco, Isabela volta a atender")
            transferido[number] = False
            conversa_ativa_id.pop(number, None)
            conversa_id_atual = None
            esta_transferido = False

        if number and not esta_transferido:
            conversa_ativa_no_banco = buscar_conversa_humana_ativa(number)
            if conversa_ativa_no_banco:
                esta_transferido = True
                transferido[number] = True
                conversa_ativa_id[number] = conversa_ativa_no_banco
                conversa_id_atual = conversa_ativa_no_banco

        if esta_transferido:
            texto_cliente_thread = extrair_texto(msg) or chat.get("wa_lastMessageTextVote")
            if isinstance(texto_cliente_thread, str) and texto_cliente_thread.strip():
                if conversa_id_atual:
                    inserir_mensagem_atendimento(conversa_id_atual, "cliente", texto_cliente_thread.strip())
            return "ok", 200

        msg_type = msg.get("type", "")
        media_type = msg.get("mediaType", "")
        mimetype = str(msg.get("mimetype", ""))
        is_ptt = msg.get("PTT", False) or msg.get("ptt", False)

        is_audio = (
            msg_type in ("audio", "ptt") or
            media_type == "ptt" or
            is_ptt or
            mimetype.startswith("audio")
        )

        is_image = (
            msg_type in ("image",) or
            media_type == "image" or
            mimetype.startswith("image")
        )

        print(f"TYPE:{msg_type} MEDIA:{media_type} PTT:{is_ptt} IS_AUDIO:{is_audio} IS_IMAGE:{is_image}")

        if is_image and number in aguardando_receita:
            message_id_completo = msg.get("id", "")
            image_bytes = baixar_midia_uazapi(message_id_completo) if message_id_completo else None

            if image_bytes:
                dados_receita = extrair_dados_receita(image_bytes) or {}
                nao_parece_receita = dados_receita.get("e_receita_medica") is False
                if nao_parece_receita and fotos_nao_reconhecidas.get(number, 0) < MAX_FOTOS_NAO_RECONHECIDAS:
                    fotos_nao_reconhecidas[number] = fotos_nao_reconhecidas.get(number, 0) + 1
                    print(f"[RECEITA] foto nao parece receita ({fotos_nao_reconhecidas[number]}): pedindo outra")
                    mensagem_outra_foto = (
                        "Essa foto não parece ser de uma receita médica. 🤔 Pode me enviar uma foto da receita, "
                        "bem legível e completa, mostrando o nome do paciente, o medicamento, a data e a "
                        "assinatura com o registro (CRM ou CRO) de quem receitou?"
                    )
                    send(number, mensagem_outra_foto)
                    registrar_resposta_no_historico(number, mensagem_outra_foto)
                    registrar_conversa(number, "[Foto enviada nao parece receita]", mensagem_outra_foto)
                    return "ok", 200
                fotos_nao_reconhecidas.pop(number, None)
                dados_venda = aguardando_receita.pop(number)
                foto_url = subir_foto_receita(image_bytes, number)
                salvar_receita_pendente(number, dados_venda, dados_receita, foto_url)

                mensagem_confirmacao = (
                    "Recebemos sua receita! Ela será analisada pelo nosso farmacêutico responsável, "
                    "e assim que for aprovada, já providenciamos a entrega. Te aviso por aqui assim que "
                    "tiver novidade! 😊"
                )
                send(number, mensagem_confirmacao)
                registrar_resposta_no_historico(number, mensagem_confirmacao)
                registrar_conversa(number, "[Foto da receita recebida]", mensagem_confirmacao)
                notificar_farmaceutico_receita_pendente(number, dados_venda, dados_receita)
                encerrado[number] = True
            else:
                send(number, "Não consegui acessar a foto da receita. Pode tentar enviar novamente?")

            return "ok", 200

        text = None

        if is_audio:
            audio_url = extrair_url_midia(msg)
            print("AUDIO URL:", audio_url)

            if audio_url:
                audio_bytes = baixar_audio(audio_url)
                if audio_bytes:
                    text = transcrever_audio(audio_bytes)
                    if not text:
                        send(number, "Desculpe, não consegui entender o áudio. Pode digitar sua mensagem?")
                        return "ok", 200
                else:
                    send(number, "Desculpe, não consegui processar o áudio. Pode digitar sua mensagem?")
                    return "ok", 200
            else:
                send(number, "Desculpe, não consegui acessar o áudio. Pode digitar sua mensagem?")
                return "ok", 200
        elif is_image:
            return "ok", 200
        else:
            text = extrair_texto(msg) or chat.get("wa_lastMessageTextVote")

        if not number or not text:
            return "ok", 200

        if not isinstance(text, str):
            return "ok", 200

        text = text.strip()
        if not text:
            return "ok", 200

        if mensagem_foi_editada(msg):
            do_cliente = [m["content"] for m in historico.get(number, []) if m.get("role") == "user"]
            if do_cliente and edicao_sem_mudanca_relevante(text, do_cliente[-1]):
                print(f"[EDITADA] edicao sem mudanca relevante, sem nova resposta: {number}")
                return "ok", 200
            if do_cliente:
                print(f"[EDITADA] edicao mudou o pedido, respondendo a correcao: {number}")
                historico[number].append({
                    "role": "system",
                    "content": (
                        "O cliente EDITOU a mensagem anterior dele. A proxima mensagem e a versao corrigida e "
                        "substitui a anterior: responda so a ela, sem repetir o que ja foi dito e sem somar os "
                        "dois pedidos."
                    ),
                })

        if number and e_pedido_de_retirada(text):
            pedido_retirada[number] = True
            print(f"[RETIRADA] Cliente {number} avisou que vai retirar/buscar pessoalmente")

        if number in aguardando_oferta_complementar:
            oferta = aguardando_oferta_complementar[number]
            dados_venda_original = oferta["dados_venda"]
            itens_originais = oferta["itens_resolvidos"]
            complementar = oferta["complementar"]

            aceitou = e_resposta_afirmativa(text)
            recusou = e_resposta_negativa(text)

            if not aceitou and not recusou:
                valor_total_original = sum(float(item.get("quantidade", 1)) * float(item.get("valor_unitario", 0)) for item in itens_originais)
                preco_complementar = complementar.get("preco") or 0
                valor_total_com_complementar = valor_total_original + float(preco_complementar)
                valor_original_txt = f"R$ {valor_total_original:.2f}".replace(".", ",")
                valor_com_complementar_txt = f"R$ {valor_total_com_complementar:.2f}".replace(".", ",")
                mensagem_esclarecimento = f"Seu pedido fica {valor_original_txt}. Se incluir o {complementar['nome']} também, o total fica {valor_com_complementar_txt}. Quer incluir? 😊"
                send(number, mensagem_esclarecimento)
                registrar_resposta_no_historico(number, mensagem_esclarecimento)
                registrar_conversa(number, text, mensagem_esclarecimento)
                return "ok", 200

            aguardando_oferta_complementar.pop(number)

            itens_pedido = []
            valor_total_pedido = 0.0
            unidade_id_escolhida = None

            for item in itens_originais:
                unidade_id_item = escolher_loja_para_produto(item["produto_id"]) if item["produto_id"] else None
                if unidade_id_escolhida is None:
                    unidade_id_escolhida = unidade_id_item
                qtd = item.get("quantidade", 1)
                valor_unit = item.get("valor_unitario", 0)
                registrar_venda(number, item.get("produto"), qtd, valor_unit, unidade_id=unidade_id_item, produto_id=item["produto_id"])
                itens_pedido.append({"qtd": int(round(float(qtd))), "produto": item.get("produto")})
                valor_total_pedido += float(qtd) * float(valor_unit)

            if aceitou:
                preco_complementar = complementar.get("preco") or 0
                registrar_venda(number, complementar.get("nome"), 1, preco_complementar, unidade_id=unidade_id_escolhida, produto_id=complementar.get("id"))
                itens_pedido.append({"qtd": 1, "produto": complementar.get("nome")})
                valor_total_pedido = round(valor_total_pedido + float(preco_complementar), 2)

            eh_retirada_atual = pedido_retirada.get(number, False)
            valor_antes_taxa = valor_total_pedido
            itens_pedido, valor_total_pedido = aplicar_taxa_entrega(
                itens_pedido, valor_total_pedido, eh_retirada=eh_retirada_atual
            )

            criar_pedido_com_itens(number, nome_cliente=dados_venda_original.get("nome_cliente"), endereco=dados_venda_original.get("endereco"), forma_pagamento=dados_venda_original.get("forma_pagamento"), itens=itens_pedido, valor_total=round(valor_total_pedido, 2), unidade_id=unidade_id_escolhida)

            if not eh_retirada_atual and valor_total_pedido > valor_antes_taxa:
                valor_txt = f"R$ {valor_total_pedido:.2f}".replace(".", ",")
                mensagem_taxa = (
                    f"Como o valor do pedido ficou abaixo de R$ 15,00, será cobrada uma taxa de "
                    f"entrega de R$ 3,50, ficando o total em {valor_txt}. 😊"
                )
                send(number, mensagem_taxa)
                registrar_resposta_no_historico(number, mensagem_taxa)

            mensagem_final = (
                "Seu pedido foi registrado! Pode passar na farmácia para retirar quando preferir. "
                "Foi um prazer te atender! 😊\n\n"
                "Que tal deixar uma avaliação para nos ajudar a melhorar?\n"
                "⭐ Farmácia Saúde e Vida: https://search.google.com/local/writereview?placeid=ChIJAQBsTgC5rgARK0oiw3CQOpg\n\n"
                "Obrigada pela preferência! Volte sempre. 💙"
            ) if eh_retirada_atual else (
                "Seu pedido foi registrado e a entrega já está sendo providenciada! "
                "Foi um prazer te atender! 😊\n\n"
                "Que tal deixar uma avaliação para nos ajudar a melhorar?\n"
                "⭐ Farmácia Saúde e Vida: https://search.google.com/local/writereview?placeid=ChIJAQBsTgC5rgARK0oiw3CQOpg\n\n"
                "Obrigada pela preferência! Volte sempre. 💙"
            )
            send(number, mensagem_final)
            registrar_conversa(number, text, mensagem_final)
            encerrado[number] = True
            pedido_retirada.pop(number, None)
            return "ok", 200

        if number and e_mensagem_de_despedida(text):
            print(f"[SILENCIO] Mensagem de despedida/reconhecimento curto ignorada para {number}: {text}")
            encerrado[number] = True
            return "ok", 200

        if number and encerrado.get(number):
            encerrado[number] = False

        if number:
            marcar_seguimento_respondido(number)
            ultima_mensagem_cliente[number] = datetime.now(pytz.timezone("America/Sao_Paulo"))
            estagios_enviados[number] = set()

        if number and mensagem_pede_desconto(text):
            print(f"[DESCONTO] Pedido de desconto detectado em codigo - transferindo direto: {number}")
            nome_conhecido_desconto = nomes_conhecidos.get(number)
            if not nome_conhecido_desconto:
                nome_conhecido_desconto, _ = extrair_nome_e_pergunta_original(number)
            registrar_nome_conhecido(number, nome_conhecido_desconto)

            transferido[number] = True
            mensagem_transferencia = (
                "Poxa, eu não consigo fazer desconto por aqui, mas vou te conectar com "
                "uma de nossas atendentes agora pra ver o que dá pra fazer, só um "
                "momento! 😊"
            )
            send(number, mensagem_transferencia)
            registrar_resposta_no_historico(number, mensagem_transferencia)

            motivo_texto = "Cliente pediu desconto"
            if nome_conhecido_desconto:
                motivo_texto += f" - Nome: {nome_conhecido_desconto}"

            conversa_id_criada = registrar_conversa(
                number, text, mensagem_transferencia,
                transferida=True,
                motivo=motivo_texto,
                retornar_id=True,
            )
            if conversa_id_criada:
                conversa_ativa_id[number] = conversa_id_criada
            transferir_com_distribuicao_automatica(number, conversa_id_criada)
            return "ok", 200

        reply = ask_openai(number, text)

        if reply and nomes_conhecidos.get(number):
            reply_normalizado = reply.strip().lower().replace("é", "e")
            if "qual e o seu nome" in reply_normalizado:
                print(f"[NOME JA CONHECIDO] Pergunta de nome desnecessaria interceptada para {number}")
                nova_reply = forcar_transferencia_sem_pergunta_nome(number)
                if nova_reply:
                    reply = nova_reply

        if reply:
            if "TRANSFERIR_FARMACEUTICO" in reply:
                nome_cliente_transferencia, pergunta_original = extrair_nome_e_pergunta_original(number)
                registrar_nome_conhecido(number, nome_cliente_transferencia)
                pergunta_para_exibir = pergunta_original or text
                transferido[number] = True
                mensagens_farmaceutico[number] = []
                ultimo_cliente_transferido = number
                print(f"CONVERSA TRANSFERIDA PARA FARMACEUTICO: {number}")
                mensagem_transferencia = "Vou te conectar com nosso farmacêutico para te orientar melhor sobre isso, só um momento! 😊"
                send(number, mensagem_transferencia)
                registrar_resposta_no_historico(number, mensagem_transferencia)
                motivo_texto = "Cliente pediu indicacao/sugestao de medicamento"
                if nome_cliente_transferencia:
                    motivo_texto += f" - Nome: {nome_cliente_transferencia}"
                conversa_id_criada = registrar_conversa(
                    number, pergunta_para_exibir, mensagem_transferencia,
                    transferida=True,
                    motivo=motivo_texto,
                    retornar_id=True,
                )
                if conversa_id_criada:
                    conversa_ativa_id[number] = conversa_id_criada

                nome_txt = f"Nome: {nome_cliente_transferencia}\n" if nome_cliente_transferencia else ""
                resumo_para_farmaceutico = (
                    f"📋 Novo atendimento transferido!\n"
                    f"{nome_txt}"
                    f"Cliente: {number}\n"
                    f"Abrir conversa direto com o cliente: https://wa.me/{number}\n"
                    f"Pergunta do cliente: \"{pergunta_para_exibir}\"\n\n"
                    f"Fale diretamente com o cliente pelo link acima. Quando terminar, "
                    f"envie aqui /voltarbot seguido do resumo da orientacao "
                    f"(ex: /voltarbot Recomendei Dipirona 500mg, 1 comprimido a cada 6 horas)."
                )
                send(FARMACEUTICO_TESTE, resumo_para_farmaceutico)
            elif "TRANSFERIR_HUMANO" in reply:
                nome_cliente_transferencia, pergunta_original = extrair_nome_e_pergunta_original(number)
                registrar_nome_conhecido(number, nome_cliente_transferencia)
                pergunta_para_exibir = pergunta_original or text
                transferido[number] = True
                print(f"CONVERSA TRANSFERIDA PARA ATENDENTE HUMANO (fila do painel): {number}")
                mensagem_transferencia = "Vou te conectar com uma de nossas atendentes, só um momento! 😊"
                send(number, mensagem_transferencia)
                registrar_resposta_no_historico(number, mensagem_transferencia)
                motivo_texto = "Cliente pediu desconto"
                if nome_cliente_transferencia:
                    motivo_texto += f" - Nome: {nome_cliente_transferencia}"
                conversa_id_criada = registrar_conversa(
                    number, pergunta_para_exibir, mensagem_transferencia,
                    transferida=True,
                    motivo=motivo_texto,
                    retornar_id=True,
                )
                if conversa_id_criada:
                    conversa_ativa_id[number] = conversa_id_criada
                transferir_com_distribuicao_automatica(number, conversa_id_criada)
            elif "TRANSFERIR_ENCOMENDA" in reply:
                nome_cliente_transferencia, pergunta_original = extrair_nome_e_pergunta_original(number)
                registrar_nome_conhecido(number, nome_cliente_transferencia)
                pergunta_para_exibir = pergunta_original or text
                transferido[number] = True
                print(f"CONVERSA TRANSFERIDA PARA ATENDENTE HUMANO (encomenda, fila do painel): {number}")
                mensagem_transferencia = (
                    "Vou verificar com nossa equipe a possibilidade de encomendar esse item para "
                    "você, só um momento! 😊"
                )
                send(number, mensagem_transferencia)
                registrar_resposta_no_historico(number, mensagem_transferencia)
                motivo_texto = "Encomenda de medicamento indisponivel"
                if nome_cliente_transferencia:
                    motivo_texto += f" - Nome: {nome_cliente_transferencia}"
                conversa_id_criada = registrar_conversa(
                    number, pergunta_para_exibir, mensagem_transferencia,
                    transferida=True,
                    motivo=motivo_texto,
                    retornar_id=True,
                )
                if conversa_id_criada:
                    conversa_ativa_id[number] = conversa_id_criada
                transferir_com_distribuicao_automatica(number, conversa_id_criada)
            elif "CONSULTAR_ENTREGA" in reply:
                mensagem_status = consultar_status_entrega(number)
                send(number, mensagem_status)
                registrar_resposta_no_historico(number, mensagem_status)
                registrar_conversa(number, text, mensagem_status)
            elif "Foi um prazer te atender" in reply:
                dados_venda = extrair_dados_venda(number)
                itens_pedido_extraidos = produtos_da_venda(dados_venda)

                valor_negociado_aplicar = precos_negociados.pop(number, None)
                if valor_negociado_aplicar and len(itens_pedido_extraidos) == 1:
                    print(f"[PRECO NEGOCIADO] Aplicando R$ {valor_negociado_aplicar:.2f} em codigo para {number}")
                    itens_pedido_extraidos[0]["valor_unitario"] = valor_negociado_aplicar

                if segurar_pedido_para_conferir(
                    number, text, itens_pedido_extraidos,
                    preco_negociado=bool(valor_negociado_aplicar),
                ):
                    if valor_negociado_aplicar:
                        precos_negociados[number] = valor_negociado_aplicar
                    return "ok", 200

                nomes_controlados = [
                    item.get("produto") for item in itens_pedido_extraidos
                    if eh_controlado(item.get("produto"))
                ]
                if dados_venda and nomes_controlados:
                    aguardando_receita[number] = dados_venda
                    mensagem_receita = (
                        "Para finalizar a compra, preciso que você me envie uma foto da receita "
                        f"médica de: {', '.join(nomes_controlados)}, por favor! 📋"
                    )
                    send(number, mensagem_receita)
                    registrar_resposta_no_historico(number, mensagem_receita)
                    registrar_conversa(number, text, mensagem_receita)
                else:
                    itens_resolvidos = []
                    for item in itens_pedido_extraidos:
                        produto_id_item = buscar_produto_por_nome(item.get("produto"))
                        itens_resolvidos.append({**item, "produto_id": produto_id_item})

                    produto_id_principal = itens_resolvidos[0]["produto_id"] if itens_resolvidos else None
                    complementar = buscar_produto_complementar(produto_id_principal) if produto_id_principal else None

                    if complementar and complementar.get("nome"):
                        aguardando_oferta_complementar[number] = {
                            "dados_venda": dados_venda,
                            "itens_resolvidos": itens_resolvidos,
                            "complementar": complementar,
                        }
                        preco_txt = ""
                        if complementar.get("preco"):
                            preco_formatado = f"{complementar['preco']:.2f}".replace(".", ",")
                            preco_txt = f" por apenas R$ {preco_formatado}"
                        mensagem_oferta = (
                            f"Antes de finalizar, que tal aproveitar e levar também "
                            f"{complementar['nome']}{preco_txt}? É um ótimo complemento "
                            f"para o que você está comprando! Posso incluir? 😊"
                        )
                        send(number, mensagem_oferta)
                        registrar_resposta_no_historico(number, mensagem_oferta)
                        registrar_conversa(number, text, mensagem_oferta)
                    else:
                        send(number, reply)
                        registrar_conversa(number, text, reply)

                        if itens_resolvidos:
                            itens_pedido = []
                            valor_total_pedido = 0.0
                            unidade_id_escolhida = None
                            for item in itens_resolvidos:
                                unidade_id_item = (
                                    escolher_loja_para_produto(item["produto_id"])
                                    if item["produto_id"] else None
                                )
                                if unidade_id_escolhida is None:
                                    unidade_id_escolhida = unidade_id_item
                                qtd = item.get("quantidade", 1)
                                valor_unit = item.get("valor_unitario", 0)
                                registrar_venda(
                                    number,
                                    item.get("produto"),
                                    qtd,
                                    valor_unit,
                                    unidade_id=unidade_id_item,
                                    produto_id=item["produto_id"],
                                )
                                itens_pedido.append({
                                    "qtd": int(round(float(qtd))),
                                    "produto": item.get("produto"),
                                })
                                valor_total_pedido += float(qtd) * float(valor_unit)

                            eh_retirada_atual = pedido_retirada.get(number, False)
                            valor_antes_taxa = valor_total_pedido
                            itens_pedido, valor_total_pedido = aplicar_taxa_entrega(
                                itens_pedido, valor_total_pedido, eh_retirada=eh_retirada_atual
                            )

                            criar_pedido_com_itens(
                                number,
                                nome_cliente=dados_venda.get("nome_cliente"),
                                endereco=dados_venda.get("endereco"),
                                forma_pagamento=dados_venda.get("forma_pagamento"),
                                itens=itens_pedido,
                                valor_total=round(valor_total_pedido, 2),
                                unidade_id=unidade_id_escolhida,
                            )

                            if not eh_retirada_atual and valor_total_pedido > valor_antes_taxa:
                                valor_txt = f"R$ {valor_total_pedido:.2f}".replace(".", ",")
                                mensagem_taxa = (
                                    f"Como o valor do pedido ficou abaixo de R$ 15,00, será cobrada uma "
                                    f"taxa de entrega de R$ 3,50, ficando o total em {valor_txt}. 😊"
                                )
                                send(number, mensagem_taxa)
                                registrar_resposta_no_historico(number, mensagem_taxa)
                                registrar_conversa(number, "[Taxa de entrega informada]", mensagem_taxa)

                        encerrado[number] = True
                        pedido_retirada.pop(number, None)
                        print(f"CONVERSA ENCERRADA (aguardando so despedidas): {number}")
            else:
                if contem_marcador_de_controle(reply):
                    print(f"[AVISO] Marcador de controle quase vazou pro cliente no fallback final: {reply!r}")
                    reply = "Desculpe, pode repetir sua mensagem? Tive um probleminha aqui. 😊"
                send(number, reply)
                registrar_conversa(number, text, reply)

    except Exception as e:
        print("ERROR:", e)

    return "ok", 200


def segurar_pedido_para_conferir(number, texto_cliente, itens, preco_negociado=False):
    """Confere, em codigo, se cada item do pedido existe no estoque com aquela dosagem e
    aquele preco. Se algum nao bater, NAO fecha: pergunta ao cliente (True = segurou).
    Os itens conferidos recebem o nome completo do catalogo."""
    duvidas = []
    if itens:
        for item in itens:
            try:
                produto, opcoes = conferir_item_do_pedido(
                    item.get("produto"), None if preco_negociado else item.get("valor_unitario")
                )
            except Exception as e:
                print("[CONFERENCIA] catalogo indisponivel, seguindo sem conferir:", e)
                conferencias_do_pedido.pop(number, None)
                return False
            if produto:
                item["produto"] = catalogo_nome_exibicao(produto)
            else:
                duvidas.append((item, opcoes))
    if itens and not duvidas:
        conferencias_do_pedido.pop(number, None)
        return False

    # a frase de encerramento que a IA escreveu nao foi enviada: sai do historico
    if historico.get(number) and historico[number][-1].get("role") == "assistant":
        historico[number].pop()
    vezes = conferencias_do_pedido.get(number, 0) + 1
    conferencias_do_pedido[number] = vezes
    print(f"[CONFERENCIA] pedido segurado ({vezes}): {[d[0] for d in duvidas] or 'sem itens'}")

    if vezes >= 3:
        conferencias_do_pedido.pop(number, None)
        transferido[number] = True
        mensagem = "Vou pedir para uma de nossas atendentes confirmar os itens do seu pedido, só um momento! 😊"
        send(number, mensagem)
        registrar_resposta_no_historico(number, mensagem)
        conversa_id = registrar_conversa(
            number, texto_cliente, mensagem, transferida=True,
            motivo="Conferir itens do pedido (produto, dosagem ou preco nao bateu com o estoque)", retornar_id=True,
        )
        if conversa_id:
            conversa_ativa_id[number] = conversa_id
        transferir_com_distribuicao_automatica(number, conversa_id)
        return True

    partes = ["Antes de fechar seu pedido, preciso confirmar uma coisinha:"]
    for item, opcoes in duvidas:
        if opcoes:
            linhas = "\n".join(
                "• " + catalogo_nome_exibicao(p) + ": R$ "
                + f"{float(p.get('preco_venda') or p.get('preco') or 0):.2f}".replace(".", ",")
                for p in opcoes
            )
            partes.append(f"Qual destas opções você quer para *{item.get('produto')}*?\n{linhas}")
        else:
            partes.append(f"Não encontrei *{item.get('produto')}* no estoque. Pode me dizer o nome e a dosagem de novo?")
    if not duvidas:
        partes.append("Pode me dizer quais produtos e quantas unidades você quer levar?")
    mensagem = "\n\n".join(partes)
    send(number, mensagem)
    registrar_resposta_no_historico(number, mensagem)
    registrar_conversa(number, texto_cliente, mensagem)
    return True


def registrar_resposta_no_historico(number, texto):
    if number not in historico:
        historico[number] = []
    historico[number].append({"role": "assistant", "content": texto})


def forcar_transferencia_sem_pergunta_nome(number):
    if number not in historico:
        return None

    nome = nomes_conhecidos.get(number, "")
    historico[number].append({
        "role": "system",
        "content": (
            f"O nome do cliente ja e conhecido ({nome}) - ele NAO precisa "
            "responder nada sobre isso, a pergunta que voce ia fazer sobre o "
            "nome foi cancelada. Va direto para a decisao de transferencia: "
            "responda AGORA e SOMENTE com uma destas palavras (a mais "
            "adequada ao que o cliente pediu): TRANSFERIR_FARMACEUTICO, "
            "TRANSFERIR_HUMANO ou TRANSFERIR_ENCOMENDA. Nao escreva mais "
            "nada alem disso."
        )
    })

    instrucao = SYSTEM_PROMPT + " Esta NAO e a primeira mensagem. NAO se apresente. Responda diretamente."
    if nome:
        instrucao += (
            f" IMPORTANTE: o nome deste cliente ja e conhecido: {nome}. "
            "Nunca pergunte o nome dele de novo."
        )

    messages = [{"role": "system", "content": instrucao}] + historico[number][-12:]
    h = {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"}
    b = {"model": "gpt-4o-mini", "messages": messages}

    try:
        r = requests.post(
            "https://api.openai.com/v1/chat/completions",
            json=b, headers=h, timeout=30
        )
        r.raise_for_status()
        resultado = r.json()
        if not resultado.get("choices"):
            return None
        nova_reply = resultado["choices"][0]["message"]["content"]
        historico[number].append({"role": "assistant", "content": nova_reply})
        return nova_reply
    except Exception as e:
        print("ERRO ao forcar transferencia sem pergunta de nome:", e)
        return None


def buscar_ultimo_pedido_cliente(number):
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        return None
    try:
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
        }
        params = f"cliente_telefone=eq.{number}&order=criado_em.desc&limit=1&select=nome_cliente,endereco,forma_pagamento"
        r = requests.get(f"{SUPABASE_URL}/rest/v1/pedidos?{params}", headers=headers, timeout=15)
        dados = r.json()
        if not dados:
            return None
        pedido = dados[0]
        if not pedido.get("nome_cliente") and not pedido.get("endereco"):
            return None
        return pedido
    except Exception as e:
        print("ERRO ao buscar ultimo pedido do cliente:", e)
        return None


PALAVRAS_DE_SAUDACAO = {
    "oi", "oie", "oii", "oiii", "ola", "opa", "alo", "hey", "ei", "bom", "boa", "dia", "tarde", "noite",
    "tudo", "bem", "td", "bao", "beleza", "blz", "como", "vai", "voce", "vc", "voces", "vcs", "esta", "ta",
    "e", "ai", "isabela", "por", "favor", "pessoal", "gente", "moca", "amiga",
}


def e_so_saudacao(texto):
    palavras = re.findall(r"[a-z0-9]+", catalogo_sem_acento(texto or ""))
    return all(p in PALAVRAS_DE_SAUDACAO for p in palavras)


def ask_openai(number, text):
    eh_conversa_nova = number not in historico
    ultimo_pedido = None
    if eh_conversa_nova:
        historico[number] = []

        ultimo_pedido = buscar_ultimo_pedido_cliente(number)
        if ultimo_pedido:
            partes_conhecidas = []
            if ultimo_pedido.get("nome_cliente"):
                partes_conhecidas.append(f"Nome: {ultimo_pedido['nome_cliente']}")
            if ultimo_pedido.get("endereco"):
                partes_conhecidas.append(f"Endereco: {ultimo_pedido['endereco']}")
            if partes_conhecidas:
                historico[number].append({
                    "role": "system",
                    "content": (
                        "Este cliente ja comprou antes. Dados do pedido mais recente dele: "
                        + "; ".join(partes_conhecidas) + ". "
                        "Quando ele for fechar um novo pedido, NAO peca essas informacoes do zero - "
                        "confirme com ele se nome e endereco continuam os mesmos "
                        "(pode perguntar de forma direta, tipo 'posso confirmar a entrega no mesmo "
                        "endereco de sempre?'), e so peca de novo o que ele disser que mudou ou o que "
                        "estiver faltando. A forma de pagamento SEMPRE deve ser perguntada de novo, "
                        "mesmo que ele ja tenha usado uma antes - nunca reutilize automaticamente. "
                        "Se ele disser que vai buscar/retirar pessoalmente, NAO peca endereco."
                    )
                })

    historico[number].append({"role": "user", "content": text})

    historico[number] = [
        m for m in historico[number]
        if isinstance(m.get("content"), str) and m["content"].strip()
    ]

    saudacao = get_saudacao()

    if eh_conversa_nova:
        nome_conhecido = None
        if ultimo_pedido and ultimo_pedido.get("nome_cliente"):
            nome_conhecido = ultimo_pedido["nome_cliente"].strip().split(" ")[0]
            nomes_conhecidos[number] = nome_conhecido
        if ultimo_pedido and ultimo_pedido.get("endereco"):
            enderecos_conhecidos[number] = ultimo_pedido["endereco"]

        chamado = f"{saudacao}, {nome_conhecido}!" if nome_conhecido else f"{saudacao}!"
        apresentacao = f"{chamado} Sou a Isabela, atendente virtual da Farmácia Saúde e Vida."
        if e_so_saudacao(text):
            instrucao = (
                SYSTEM_PROMPT
                + " Esta e a PRIMEIRA mensagem. Voce DEVE responder EXATAMENTE com:"
                + f" {apresentacao} Como posso te ajudar hoje? e nada mais."
            )
        else:
            # o cliente ja chegou perguntando: apresenta e responde na mesma mensagem
            instrucao = (
                SYSTEM_PROMPT
                + " Esta e a PRIMEIRA mensagem e o cliente JA fez um pedido ou pergunta. Comece com EXATAMENTE:"
                + f" {apresentacao} Em seguida, na MESMA mensagem, responda ao que ele pediu,"
                + " seguindo todas as regras. NAO pergunte 'como posso te ajudar'. Se a regra mandar responder"
                + " SOMENTE com um comando (TRANSFERIR_FARMACEUTICO, TRANSFERIR_HUMANO, TRANSFERIR_ENCOMENDA ou"
                + " CONSULTAR_ENTREGA), escreva so o comando, sem a apresentacao."
            )
    else:
        instrucao = SYSTEM_PROMPT + " Esta NAO e a primeira mensagem. NAO se apresente. Responda diretamente."

    nome_ja_conhecido = nomes_conhecidos.get(number)
    endereco_ja_conhecido = enderecos_conhecidos.get(number)

    partes_reforco = []
    if nome_ja_conhecido:
        partes_reforco.append(f"nome ({nome_ja_conhecido})")
    if endereco_ja_conhecido:
        partes_reforco.append(f"endereco ({endereco_ja_conhecido})")

    if partes_reforco:
        instrucao += (
            " IMPORTANTE: os seguintes dados deste cliente ja sao conhecidos: "
            + "; ".join(partes_reforco)
            + ". NUNCA peca esses dados de novo (nem o nome antes de transferir, nem "
            "endereco no FLUXO DE PEDIDO OBRIGATORIO, EXCETO se for retirada, onde nunca "
            "se pede endereco) - use-os diretamente, e peca so o "
            "que realmente faltar (por exemplo, o CPF, se ainda nao foi informado nesta "
            "conversa) ou o que o cliente disser que mudou. A forma de pagamento SEMPRE "
            "deve ser perguntada de novo a cada pedido."
        )

    if pedido_retirada.get(number):
        instrucao += (
            " IMPORTANTE: este cliente ja avisou que vai buscar/retirar o pedido "
            "pessoalmente. NAO peca endereco nenhum, e NAO mencione taxa de entrega "
            "nem nada relacionado a entrega - o pedido e para retirada no balcao."
        )

    valor_negociado_reforco_msg = precos_negociados.get(number)
    if valor_negociado_reforco_msg:
        instrucao += (
            f" IMPORTANTE: um atendente humano ja combinou com este cliente o valor de "
            f"R$ {valor_negociado_reforco_msg:.2f} para o produto em negociacao (em vez do preco "
            "de tabela). Use EXATAMENTE esse valor ao confirmar ou fechar esse pedido."
        )

    bloco_catalogo = ""
    try:
        anteriores = [m["content"] for m in historico[number][:-1] if m.get("role") == "user"]
        bloco_catalogo = contexto_catalogo(text, anteriores)
        if bloco_catalogo:
            print(f"[CATALOGO] contexto real injetado para {number}")
            instrucao += bloco_catalogo
    except Exception as e:
        print("[CATALOGO] falha ao injetar:", e)

    messages = [{"role": "system", "content": instrucao}] + historico[number][-12:]

    h = {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"}
    b = {"model": "gpt-4o-mini", "messages": messages}

    try:
        r = requests.post(
            "https://api.openai.com/v1/chat/completions",
            json=b, headers=h, timeout=30
        )
        r.raise_for_status()
        resultado = r.json()

        if not resultado.get("choices"):
            return "Desculpe, tive um problema interno. Pode repetir sua mensagem?"

        reply = resultado["choices"][0]["message"]["content"]
        reply = ajustar_aviso_receita(reply, bloco_catalogo)
        historico[number].append({"role": "assistant", "content": reply})
        return reply

    except requests.exceptions.Timeout:
        return "Desculpe, demorei para responder. Pode repetir?"

    except requests.exceptions.HTTPError as e:
        print("ERRO HTTP OpenAI:", str(e))
        return "Estou com uma instabilidade agora. Tente novamente em instantes!"

    except Exception as e:
        print("ERRO inesperado OpenAI:", str(e))
        return "Ocorreu um erro inesperado. Por favor, tente novamente."


def ajustar_aviso_receita(reply, bloco_catalogo):
    """Remove a marca interna [EXIGE RECEITA] e, se a resposta citar um produto marcado
    e a IA nao avisou da receita, acrescenta o aviso fixo (decidido pelo dado, nao pela IA)."""
    import re as _r
    import unicodedata as _u

    def _norm(t):
        t = _u.normalize("NFD", t or "")
        t = "".join(c for c in t if _u.category(c) != "Mn")
        return _r.sub(r"[^a-z0-9]", "", t.lower())

    marcados = []
    for linha in (bloco_catalogo or "").splitlines():
        if "[EXIGE RECEITA]" in linha and linha.strip().startswith("- "):
            nome = linha.strip()[2:].split(" | R$")[0]
            chave = _norm(nome)[:16]
            if chave:
                marcados.append(chave)
    reply = _r.sub(r"\s*\[\s*EXIGE\s+RECEITA\s*\]", "", reply, flags=_r.IGNORECASE)
    reply = _r.sub(r"[ \t]*\|[ \t]*(?=\n|$)", "", reply)
    rn = _norm(reply)
    if marcados and any(c in rn for c in marcados) and "receita" not in rn:
        reply = reply.rstrip() + "\n\nAtenção: para os itens que exigem receita, é necessário apresentar a receita médica válida na entrega ou retirada."
    return reply


def oferecer_produto_proativamente(number):
    if number not in historico:
        historico[number] = []

    instrucao = (
        SYSTEM_PROMPT
        + " O farmaceutico acabou de orientar o cliente (veja a mensagem de sistema mais recente"
        + " no historico). Agora, SEM esperar o cliente responder, ofereca proativamente o produto"
        + " recomendado, informando o nome e o preco da tabela, seguindo rigorosamente a REGRA"
        + " IMPORTANTE SOBRE RECEITA MEDICA definida acima. Pergunte se o cliente deseja finalizar"
        + " a compra. Nao se apresente novamente."
    )

    messages = [{"role": "system", "content": instrucao}] + historico[number][-12:]

    h = {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"}
    b = {"model": "gpt-4o-mini", "messages": messages}

    try:
        r = requests.post(
            "https://api.openai.com/v1/chat/completions",
            json=b, headers=h, timeout=30
        )
        r.raise_for_status()
        resultado = r.json()

        if not resultado.get("choices"):
            return

        reply = resultado["choices"][0]["message"]["content"]

        if contem_marcador_de_controle(reply):
            print(f"[AVISO] oferecer_produto_proativamente gerou um marcador de controle em vez de mensagem pro cliente: {reply!r}")
            reply = "Perfeito! Posso confirmar os dados do seu pedido pra gente finalizar? 😊"

        historico[number].append({"role": "assistant", "content": reply})
        send(number, reply)
        registrar_conversa(number, "[Retomado apos orientacao do farmaceutico]", reply)

    except Exception as e:
        print("ERRO ao oferecer produto proativamente:", e)


def send(number, text):
    h = {"token": TOKEN}
    b = {"number": number, "text": text}
    try:
        r = requests.post(BASE + "/send/text", json=b, headers=h, timeout=15)
        print("SEND:", r.status_code, r.text)
    except Exception as e:
        print("ERRO ao enviar mensagem:", e)


threading.Thread(target=verificar_seguimentos, daemon=True).start()
threading.Thread(target=verificar_lembretes_recompra, daemon=True).start()
threading.Thread(target=verificar_reaberturas_agendadas, daemon=True).start()
threading.Thread(target=verificar_sincronizacao_estoque, daemon=True).start()
threading.Thread(target=verificar_sincronizacao_produtos, daemon=True).start()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
