import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from docx import Document
from google import genai
from google.genai import errors, types

MODELOS = ["gemini-3.8-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite"]


def pedir_ao_gemini(client, prompt: str) -> str:
    """Tenta cada modelo da lista até um responder."""
    for modelo in MODELOS:
        try:
            print(f"Usando {modelo}...")
            resposta = client.models.generate_content(
                model=modelo,
                contents=prompt,
                config=types.GenerateContentConfig(temperature=0.1),
            )
            return resposta.text
        except errors.APIError as erro:
            if erro.code not in (404, 429, 500, 503):
                raise
            print(f"{modelo} falhou (erro {erro.code}).")
            time.sleep(5)

    raise RuntimeError("Nenhum modelo respondeu. Tente de novo em alguns minutos.")

def extrair_texto_pop(caminho_docx: str | Path) -> str:
    """Extrai parágrafos e tabelas de um POP (.docx)."""
    doc = Document(str(caminho_docx))
    partes = [p.text.strip() for p in doc.paragraphs if p.text.strip()]

    for indice, tabela in enumerate(doc.tables, start=1):
        partes.append(f"\n--- Tabela {indice} ---")
        for linha in tabela.rows:
            celulas = [re.sub(r"\s+", " ", c.text.strip()) for c in linha.cells]
            partes.append(" | ".join(celulas))

    return "\n".join(partes)


def limpar_xml_resposta(texto_resposta: str) -> str:
    """Remove as cercas ```xml ... ``` se o modelo as incluir."""
    limpo = (texto_resposta or "").strip()
    if limpo.startswith("```"):
        limpo = "\n".join(limpo.splitlines()[1:-1]).strip()
    return limpo


def validar_bpmn_xml(xml_str: str) -> ET.Element:
    """Confere a sintaxe, IDs duplicados e referências quebradas."""
    raiz = ET.fromstring(xml_str.encode("utf-8"))
    ids: set[str] = set()

    for elem in raiz.iter():
        elem_id = elem.get("id")
        if elem_id:
            if elem_id in ids:
                raise ValueError(f"ID duplicado: {elem_id}")
            ids.add(elem_id)

    for elem in raiz.iter():
        for atributo in ("sourceRef", "targetRef", "bpmnElement"):
            alvo = elem.get(atributo)
            if alvo and alvo not in ids:
                raise ValueError(f"Referência quebrada: {atributo}='{alvo}'")

    return raiz


def validar_processo(raiz: ET.Element) -> None:
    """Confere início, fim, desenho e nomes das decisões."""
    def buscar(nome):
        return [e for e in raiz.iter() if e.tag.split("}")[-1] == nome]

    if not buscar("startEvent") or not buscar("endEvent"):
        raise ValueError("Falta evento de início ou de fim.")

    desenhados = {e.get("bpmnElement") for e in buscar("BPMNShape") + buscar("BPMNEdge")}
    tipos = ["startEvent", "endEvent", "task", "userTask", "serviceTask",
             "manualTask", "exclusiveGateway", "sequenceFlow", "lane"]
    sem_desenho = [e.get("id") for t in tipos for e in buscar(t) if e.get("id") not in desenhados]
    if sem_desenho:
        raise ValueError(f"Elementos sem desenho: {sem_desenho}")

    fluxos = buscar("sequenceFlow")
    for gateway in buscar("exclusiveGateway"):
        saidas = [f for f in fluxos if f.get("sourceRef") == gateway.get("id")]
        if len(saidas) >= 2 and not all(f.get("name") for f in saidas):
            raise ValueError(f"Saídas sem nome no gateway {gateway.get('id')}")


def construir_prompt_bpmn(texto_pop: str, xml_bruto: str) -> str:
    return f"""
Você é um especialista em BPMN 2.0. Gere o mapeamento do processo descrito no POP,
em um XML que será aberto no Bizagi Modeler.

FONTES
- O TEXTO DO POP é a fonte da verdade.
- O XML BRUTO é só um rascunho e pode estar errado ou incompleto.
- Não invente tarefas, responsáveis ou decisões que não estejam no POP.

ANTES DE ESCREVER, identifique no POP (sem mostrar na resposta):
quem faz cada ação, a ordem, as decisões, os retornos e onde o processo termina.

LÓGICA
- Um único processo, dentro de um pool com o nome do processo.
- Uma raia para cada responsável que executa alguma ação. Não crie raia vazia.
- Cada tarefa fica na raia de quem a executa.
- Nomes de tarefas: verbo no infinitivo + objeto, com no máximo 5 palavras.
- Um evento de início.
- Decisões usam exclusiveGateway, com o nome em forma de pergunta.
- Toda saída de decisão tem nome ("Sim", "Não") e leva ao passo correto do POP.
- Se o POP mandar corrigir ou refazer algo, a seta volta para a tarefa anterior.
- Ações simultâneas usam parallelGateway para abrir e para juntar.
- Todo caminho termina em um endEvent com nome que diz o resultado.
- Não use subprocessos nem eventos de borda.

XML
- IDs únicos e referências válidas.
- Preencha incoming, outgoing e flowNodeRef de forma coerente.
- Todo elemento, raia, pool e seta precisa ter desenho no BPMNDiagram.

DESENHO
- Fluxo da esquerda para a direita.
- Tarefa 100x80, evento 36x36, gateway 50x50.
- 180 pixels entre o centro de um elemento e o do próximo.
- Raias empilhadas e com a mesma largura, com no mínimo 250 de altura.
- Deixe pelo menos 70 pixels entre qualquer elemento e as bordas da raia.
- Nenhum texto pode encostar ou passar da linha de uma raia.
- Se a raia tiver caminhos em alturas diferentes, aumente a altura dela.
- Em processos com muitas etapas, aumente a largura em vez de apertar os elementos.
DECISÕES
- O gateway nunca tem seta saindo por cima, porque o nome dele fica ali.
- O caminho "Sim" sai pela direita e segue reto, na mesma altura do gateway.
- O caminho "Não" sai por baixo e depois vira para a direita.
- A tarefa do caminho "Não" fica pelo menos 120 pixels abaixo do gateway.
- Nome do gateway com no máximo 3 palavras.
- Posicione os textos com BPMNLabel e dc:Bounds, sem encostar em setas ou caixas.
- Nome de evento de fim com no máximo 3 palavras.

RESPOSTA
- Somente o XML completo, sem explicações.

TEXTO DO POP:
{texto_pop}

XML BRUTO:
{xml_bruto}
""".strip()


def refazer_bpmn_com_ia(texto_pop: str, xml_bruto: str, max_tentativas: int = 3) -> str:
    """Pede o XML ao Gemini e tenta de novo se a validação falhar."""
    client = genai.Client()
    prompt_base = construir_prompt_bpmn(texto_pop, xml_bruto)
    prompt = prompt_base
    ultimo_erro = None

    for tentativa in range(1, max_tentativas + 1):
        print(f"Tentativa {tentativa}...")
        xml = limpar_xml_resposta(pedir_ao_gemini(client, prompt))

        try:
            validar_processo(validar_bpmn_xml(xml))
            return xml
        except (ET.ParseError, ValueError) as erro:
            ultimo_erro = erro
            print(f"Falhou: {erro}")
            prompt = (
                f"{prompt_base}\n\nSUA RESPOSTA ANTERIOR:\n{xml}\n\n"
                f"Ela tem este erro: {erro}\nCorrija e devolva o XML completo."
            )

    raise RuntimeError(f"Não gerou um XML válido. Último erro: {ultimo_erro}")


def pedir_caminho(mensagem: str) -> Path:
    return Path(input(mensagem).strip().strip("\"'"))

def identificar_xml(xml: str, caminho_pop: Path, caminho_bruto: Path) -> str:
    """Adiciona um comentário dizendo como o XML foi gerado."""
    texto = f"Corrigido com IA a partir do XML bruto ({caminho_bruto.name}) e do POP ({caminho_pop.name})"
    texto = texto.replace("--", "-")  # "--" é proibido em comentário XML
    comentario = f"<!-- {texto} -->"

    # A declaração <?xml ...?> precisa continuar na primeira linha
    if xml.startswith("<?xml"):
        fim = xml.index("?>") + 2
        return f"{xml[:fim]}\n{comentario}{xml[fim:]}"
    return f"{comentario}\n{xml}"


if __name__ == "__main__":
    caminho_pop = pedir_caminho("Caminho do POP (.docx): ")
    caminho_bruto = pedir_caminho("Caminho do XML bruto (.bpmn): ")

    texto_pop = extrair_texto_pop(caminho_pop)
    xml_bruto = caminho_bruto.read_text(encoding="utf-8")

    # 1º a IA corrige, 2º o XML recebe a identificação
    xml_corrigido = refazer_bpmn_com_ia(texto_pop, xml_bruto)
    xml_corrigido = identificar_xml(xml_corrigido, caminho_pop, caminho_bruto)

    saida = caminho_bruto.with_name(f"{caminho_bruto.stem}_corrigido_IA.bpmn")
    saida.write_text(xml_corrigido, encoding="utf-8")
    print(f"Salvo em: {saida}")