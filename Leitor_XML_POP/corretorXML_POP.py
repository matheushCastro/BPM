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
Você é um especialista em BPMN 2.0.
O TEXTO DO POP é a fonte da verdade. O XML BRUTO é só um rascunho: reorganize, crie ou remova elementos.

REGRAS:
- Crie uma raia (lane) para cada responsável citado no POP.
- Toda condição ("se", "caso", "aprovado ou não") vira um exclusiveGateway com saídas nomeadas, como "Sim" e "Não".
- Nomes de tarefas curtos: verbo no infinitivo + objeto.
- Todo caminho termina em um endEvent.
- IDs únicos e referências válidas.
- Refaça todo o BPMNDiagram, da esquerda para a direita, sem sobrepor caixas nem setas.
- Responda somente com o XML completo.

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