import os
import re
import sys
import time
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path
import xml.etree.ElementTree as ET

from google import genai


# ---------- Constantes ----------
NS_BPMN = "http://www.omg.org/spec/BPMN/20100524/MODEL"
NS_BPMNDI = "http://www.omg.org/spec/BPMN/20100524/DI"
NS_DC = "http://www.omg.org/spec/DD/20100524/DC"


TIPOS_DE_NO = ("task", "startEvent", "endEvent", "exclusiveGateway")
PALAVRAS_DE_CONDICAO = ("se ", "caso ", "quando ")
PALAVRAS_EXCLUIDAS_DO_MODELO = ("image", "tts", "live", "audio", "embedding", "exp")
MODELOS_RESERVA = ["gemini-flash-latest", "gemini-flash-lite-latest"]
QUANTIDADE_DE_MODELOS = 3
TENTATIVAS_POR_MODELO = 2
ESPERAS_EM_SEGUNDOS = (5, 15, 30)  # tempo de espera a cada vez que o modelo estiver sobrecarregado
CONTADORES_DO_RESUMO = {
    "raias": "lane", "tarefas": "task", "decisões": "exclusiveGateway",
    "fins": "endEvent", "setas": "sequenceFlow",
}

PROMPT = """Você é especialista em mapeamento de processos com BPMN 2.0.
Abaixo está um XML BPMN BRUTO, gerado automaticamente a partir de um POP (procedimento
operacional). Ele traduz o texto de forma mecânica: cada frase virou uma atividade em fila,
sem decisões, e todas ficaram numa raia genérica. O texto original de cada passo está em
bpmn:documentation. Gere um NOVO XML BPMN corrigido, fiel ao que o texto diz:

ESTRUTURA
1. Se o texto expressa uma condição ("se", "caso", "quando", "em caso de", aprovar/negar,
   disponível/indisponível...), isso é uma DECISÃO: use bpmn:exclusiveGateway com uma
   pergunta curta no name (ex.: "Pedido aprovado?"), posicionado logo após a atividade
   que verifica ou analisa. Frases que descrevem os caminhos opostos da mesma condição
   são os RAMOS do mesmo gateway, não atividades em sequência.
2. Saídas do gateway: sequenceFlow com name="Sim"/"Não" (ou rótulos que expressem a condição).
3. Se o texto diz que o processo "é encerrado" naquele ramo, esse ramo termina em um
   endEvent próprio. Só use gateway de junção se os ramos realmente continuarem juntos.
4. Frase que apenas diz que o processo termina/conclui vira endEvent, não task.
5. Não invente decisões, atividades ou responsáveis que o texto não sustente.
   Não remova atividades que existam no texto.
6. Todo elemento precisa estar conectado: startEvent só com saída, endEvent só com
   entrada, tarefas com entrada e saída.

RAIAS
7. Substitua a raia genérica por uma raia por responsável, identificado pelo sujeito
   da frase (ou pela lista de responsáveis, se houver no documentation do processo).
   Cada elemento fica na raia de quem executa. Mantenha o pool (participant).

APRESENTAÇÃO
8. Nomes de tarefa curtos (verbo + objeto, ex.: "Verificar disponibilidade").
   Mantenha a frase original em bpmn:documentation.
9. Inclua o diagrama completo (bpmndi:BPMNDiagram) com BPMNShape (dc:Bounds) e
   BPMNEdge (di:waypoint) para TODOS os elementos, raias e pool, fluxo da esquerda
   para a direita, sem sobrepor elementos, cada elemento dentro da sua raia.
10. Use os prefixos bpmn:, bpmndi:, dc:, di: e declare todos os namespaces.
11. Responda SOMENTE com o XML, sem explicação e sem ``` .

=== XML BRUTO ===
{xml}
{erros}"""#

# eu jogo meu  arq bruto bpmn neste xml {xml}
# recebe os erros que a função validar traz{erros}

# ---------- Utilidades de XML ----------

# Monta o nome completo de um elemento XML, juntando o namespace BPMN com o nome do elemento.
# Isso permite que o Python identifique corretamente os elementos dentro do XML.
def _tag(nome: str, namespace: str = NS_BPMN) -> str:
    return f"{{{namespace}}}{nome}"

# Serve para saber qual elemento e cada nó(atividade,decisão)
def _nos(raiz: ET.Element) -> dict[str, str]:
    """Mapeia id -> tipo para tarefas, eventos e gateways."""
    return {el.get("id"): tipo for tipo in TIPOS_DE_NO for el in raiz.iter(_tag(tipo))}

# ele somente liga(setas) no fluxo de acordo com a seguencia 
# a raiz e o topo do documento 
def _fluxos(raiz: ET.Element) -> list[ET.Element]:
    return list(raiz.iter(_tag("sequenceFlow")))

#Tira o embrulho (```) da resposta do Gemini, que se não eu nao consigo importar este bpmn no bizagi 
def limpar_resposta(texto: str) -> str:
    texto = re.sub(r"^```(?:xml)?\s*", "", texto.strip())
    return re.sub(r"\s*```$", "", texto).strip()

#apaga o desenho antigo e IA  gera um novo 
def remover_desenho(xml: str) -> str:
    return re.sub(r"<bpmndi:BPMNDiagram.*?</bpmndi:BPMNDiagram>", "", xml, flags=re.S)


#	Verifica a existência dos eventos inicial e final.
def erros_de_inicio_e_fim(raiz: ET.Element) -> list[str]:
    tipos = set(_nos(raiz).values())
    return [] if {"startEvent", "endEvent"} <= tipos else ["Falta startEvent ou endEvent."]

# Confere se cada seta aponta para elementos que existem.
# Se a seta cita um id que ninguém criou, anota o erro.
def erros_de_referencia(raiz: ET.Element) -> list[str]:
    ids = {el.get("id") for el in raiz.iter() if el.get("id")}
    erros = []
    for fluxo in _fluxos(raiz):
        for ref in (fluxo.get("sourceRef"), fluxo.get("targetRef")):
            if ref not in ids:
                erros.append(f"{fluxo.get('id')}: referência '{ref}' não existe.")
    return erros

#	Verifica a quantidade de entradas e saídas e os rótulos das decisões.
def _erros_do_gateway(id_: str, n_entradas: int, saidas: list[ET.Element]) -> list[str]:
    erros = []
    if n_entradas + len(saidas) < 3:
        erros.append(f"{id_}: gateway precisa de 1 entrada e 2 saídas (ou o inverso).")
    if len(saidas) >= 2 and any(not s.get("name") for s in saidas):
        erros.append(f"{id_}: saída de decisão sem rótulo (Sim/Não).")
    return erros

#	ela trata os eventos de inicio e final , atividade na função mesmo
# mais o gateway por ser mais complicado tem uma funçao somente para isto
def _erros_do_no(id_: str, tipo: str, n_entradas: int, saidas: list[ET.Element]) -> list[str]:
    n_saidas = len(saidas)
    if tipo == "startEvent" and (n_entradas or not n_saidas):
        return [f"{id_}: início deve ter só saída."]
    if tipo == "endEvent" and (n_saidas or not n_entradas):
        return [f"{id_}: fim deve ter só entrada."]
    if tipo == "task" and not (n_entradas and n_saidas):
        return [f"{id_}: tarefa sem entrada ou saída."]
    if tipo == "exclusiveGateway":
        return _erros_do_gateway(id_, n_entradas, saidas)
    return []

# Conta quantas setas entram e saem de cada elemento e entrega os números
# para a _erros_do_no conferir. Conta tudo primeiro para só depois julgar.
def erros_de_conexao(raiz: ET.Element) -> list[str]:
    entradas, saidas = Counter(), defaultdict(list)
    for fluxo in _fluxos(raiz):
        entradas[fluxo.get("targetRef")] += 1
        saidas[fluxo.get("sourceRef")].append(fluxo)
# Counter: quem nunca recebeu seta vale 0. defaultdict: quem nunca enviou vale []
    erros = []
    for id_, tipo in _nos(raiz).items():
        erros += _erros_do_no(id_, tipo, entradas[id_], saidas[id_])
    return erros

#  confere se o gemini não esqueceu de desenhar um elemento  e as setas 
def erros_de_desenho(raiz: ET.Element) -> list[str]:
    desenhados = {el.get("bpmnElement") for el in raiz.iter() if el.get("bpmnElement")}
    ids = list(_nos(raiz)) + [f.get("id") for f in _fluxos(raiz)]
    return [f"{id_} sem desenho (BPMNShape/BPMNEdge)." for id_ in ids if id_ not in desenhados]

#	Verifica se cada elemento está associado a exatamente uma raia.
# a atividade pode ser por dois reposnsaveis mais nao pode ser repetida no mapeamento em dois lugares 
def erros_de_raia(raiz: ET.Element) -> list[str]:
    referencias = Counter((r.text or "").strip() for r in raiz.iter(_tag("flowNodeRef")))
    if not referencias:
        return []
    return [f"{id_} deve estar em exatamente uma raia (está em {referencias[id_]})."
            for id_ in _nos(raiz) if referencias[id_] != 1]

# Lê a posição e o tamanho de cada elemento desenhado (as raias ficam de fora)
# e entrega para a erros_de_sobreposicao.
# x e y = canto superior esquerdo (horizontal e vertical); width e height = tamanho.
def _caixas(raiz: ET.Element, ids) -> dict[str, tuple[float, ...]]:
    caixas = {}
    for forma in raiz.iter(_tag("BPMNShape", NS_BPMNDI)):
        limites = forma.find(_tag("Bounds", NS_DC))
        id_ = forma.get("bpmnElement")
        if id_ in ids and limites is not None:
            caixas[id_] = tuple(float(limites.get(k)) for k in ("x", "y", "width", "height"))
    return caixas

# Compara duas caixas (x, y, largura, altura) e diz se uma está por cima da outra.
# Só se sobrepõem se se cruzam na horizontal E na vertical (encostar na borda não conta).
def _se_sobrepoem(a: tuple, b: tuple) -> bool:
    ax, ay, largura_a, altura_a = a
    bx, by, largura_b, altura_b = b
    return ax < bx + largura_b and bx < ax + largura_a and ay < by + altura_b and by < ay + altura_a

# Compara todos os pares de elementos e anota os que estão um por cima do outro.
# Usa a _caixas (para ler posição e tamanho) e a _se_sobrepoem (para comparar cada par).
def erros_de_sobreposicao(raiz: ET.Element) -> list[str]:
    caixas = _caixas(raiz, _nos(raiz))
    return [f"{a} e {b} se sobrepõem."
            for a, b in combinations(caixas, 2) if _se_sobrepoem(caixas[a], caixas[b])]


# Força o Gemini a verificar se há decisões baseadas nas palavras de condição.
def erros_de_decisao(raiz: ET.Element) -> list[str]:
    tem_condicao = any((d.text or "").strip().lower().startswith(PALAVRAS_DE_CONDICAO)
                       for d in raiz.iter(_tag("documentation")))
    tem_gateway = "exclusiveGateway" in _nos(raiz).values()
    if tem_condicao and not tem_gateway:
        return ["O texto tem condições ('Se...') mas não há nenhum exclusiveGateway."]
    return []

# Lista de todas as regras de validação aplicadas ao XML.
VERIFICACOES = (
    erros_de_inicio_e_fim, erros_de_referencia, erros_de_conexao,
    erros_de_desenho, erros_de_raia, erros_de_sobreposicao, erros_de_decisao,
)

# Valida a estrutura do XML e junta os erros de todas as verificações.
def validar(xml: str) -> list[str]:
    """Devolve a lista de erros encontrados (vazia = XML aceito)."""
    try:
        raiz = ET.fromstring(xml)
    except ET.ParseError as erro:
        return [f"XML mal formado: {erro}"]
    if not _fluxos(raiz):
        return ["Nenhum sequenceFlow (namespace bpmn errado?)."]

    erros = []
    for verificar in VERIFICACOES:
        erros += verificar(raiz)
    return erros


# ---------- Gemini ----------
# Define a ordem de prioridade dos modelos e ignora os que estão na lista de proibidos.
def _prioridade_do_modelo(nome: str) -> tuple:
    achado = re.search(r"gemini-(\d+(?:\.\d+)?)", nome)
    versao = float(achado.group(1)) if achado else 0
    return (-versao, "lite" in nome, nome)  # mais novo primeiro, "lite" por último


def _eh_modelo_flash(nome: str) -> bool:
    return (nome.startswith("gemini") and "flash" in nome
            and not any(p in nome for p in PALAVRAS_EXCLUIDAS_DO_MODELO))


def escolher_modelos(client: genai.Client) -> list[str]:
    """Lista os modelos flash disponíveis na chave, do mais novo ao mais antigo."""
    try:
        nomes = [m.name.removeprefix("models/") for m in client.models.list()
                 if "generateContent" in (getattr(m, "supported_actions", None) or [])]
    except Exception as erro:
        print(f"Não consegui listar os modelos: {erro}")
        return MODELOS_RESERVA
    candidatos = sorted(filter(_eh_modelo_flash, nomes), key=_prioridade_do_modelo)
    return candidatos[:QUANTIDADE_DE_MODELOS] or MODELOS_RESERVA

#eMonta o texto com até 8 erros anteriores para incluir no prompt.
def _formatar_erros(erros: list[str]) -> str:
    if not erros:
        return ""
    return "\nA tentativa anterior teve estes erros, corrija-os:\n- " + "\n- ".join(erros[:8])


def pedir_correcao(client: genai.Client, modelo: str, xml: str, erros: list[str]) -> str:
    prompt = PROMPT.format(xml=xml, erros=_formatar_erros(erros))
    resposta = client.models.generate_content(model=modelo, contents=prompt)
    return limpar_resposta(resposta.text)

#avisa caso o modelo estiver sobrecarregado na hora de gerar o cml com ia
def _esta_sobrecarregado(erro: Exception) -> bool:
    return "503" in str(erro) or "UNAVAILABLE" in str(erro)


def pedir_correcao_com_espera(client: genai.Client, modelo: str, xml: str, erros: list[str]) -> str:
    """Repete o pedido quando o modelo está sobrecarregado (erro 503)."""
    for espera in ESPERAS_EM_SEGUNDOS:
        try:
            return pedir_correcao(client, modelo, xml, erros)
        except Exception as erro:
            if not _esta_sobrecarregado(erro):
                raise
            print(f"[{modelo}] sobrecarregado, tentando de novo em {espera}s...")
            time.sleep(espera)
    return pedir_correcao(client, modelo, xml, erros)  # última tentativa: se falhar, o erro sobe

# Orquestra a correção do XML tentando modelos e rodadas até passar na validação.
def corrigir_xml(xml_bruto: str) -> str | None:
    """Devolve o XML corrigido e válido, ou None se nenhum modelo conseguiu."""
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    modelos = escolher_modelos(client)
    print("Modelos que vou tentar:", modelos)

    xml_enviado = remover_desenho(xml_bruto)
    erros: list[str] = []
    for modelo in modelos:
        print(f"Tentando {modelo}...")
        for _ in range(TENTATIVAS_POR_MODELO):
            try:
                xml = pedir_correcao_com_espera(client, modelo, xml_enviado, erros)
            except Exception as erro:
                print(f"[{modelo}] falhou: {erro}")
                break  # passa para o próximo modelo
            erros = validar(xml)
            if not erros:
                return xml
            print(f"[{modelo}] {len(erros)} erro(s): {erros[:3]}")
    return None


# ---------- Programa principal ----------

#só mostra quantidade de cada elemento 
def resumo(xml: str) -> dict[str, int]:
    raiz = ET.fromstring(xml)
    return {nome: sum(1 for _ in raiz.iter(_tag(tipo)))
            for nome, tipo in CONTADORES_DO_RESUMO.items()}


def caminho_de_saida(entrada: str) -> Path:
    caminho = Path(entrada)
    return caminho.with_name(f"{caminho.stem}_corrigido{caminho.suffix or '.bpmn'}")


def ler_caminho_de_entrada() -> str:
    if len(sys.argv) > 1:
        return sys.argv[1]
    return input("Caminho do XML bruto: ").strip().strip('"')


def main() -> None:
   #começo pedindo o caminho do bpmn bruto ele vai na função corrigir se foi possivel
   #ele cria o nome corrigido no mesmo caminho que entrou ou ele avisa que a ia não consegui gerar 

    entrada = ler_caminho_de_entrada()
    xml_bruto = Path(entrada).read_text(encoding="utf-8")

    xml_corrigido = corrigir_xml(xml_bruto)
    if xml_corrigido is None:
        print("A IA não conseguiu gerar um XML válido. Nenhum arquivo foi criado.")
        return

    saida = caminho_de_saida(entrada)
    saida.write_text(xml_corrigido, encoding="utf-8")
    print(f"Bruto:     {resumo(xml_bruto)}")
    print(f"Corrigido: {resumo(xml_corrigido)}")
    print(f"Arquivo: {saida}")


if __name__ == "__main__":
    main()