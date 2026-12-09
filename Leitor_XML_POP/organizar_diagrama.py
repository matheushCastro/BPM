import xml.etree.ElementTree as ET

NS = {"bpmn": "http://www.omg.org/spec/BPMN/20100524/MODEL",
      "bpmndi": "http://www.omg.org/spec/BPMN/20100524/DI",
      "dc": "http://www.omg.org/spec/DD/20100524/DC",
      "di": "http://www.omg.org/spec/DD/20100524/DI"}
for prefixo, uri in NS.items():
    ET.register_namespace(prefixo, uri)


def tag(nome: str) -> str:
    prefixo, local = nome.split(":")
    return f"{{{NS[prefixo]}}}{local}"


def ordenar_nos(processo) -> list[str]:
    """Ordena os elementos seguindo as setas, a partir do início."""
    fila = [e.get("id") for e in processo.findall("bpmn:startEvent", NS)]
    for no in fila:  # a fila cresce enquanto é percorrida
        for seta in processo.findall("bpmn:sequenceFlow", NS):
            if seta.get("sourceRef") == no and seta.get("targetRef") not in fila:
                fila.append(seta.get("targetRef"))
    return fila


def desenhar_caixa(plano, elemento: str, x, y, largura, altura):
    forma = ET.SubElement(plano, tag("bpmndi:BPMNShape"), id=f"{elemento}_di",
                          bpmnElement=elemento, isHorizontal="true")
    ET.SubElement(forma, tag("dc:Bounds"), x=str(x), y=str(y),
                  width=str(largura), height=str(altura))


def desenhar_seta(plano, seta, centros):
    """Desce até o corredor livre, anda na horizontal e entra no destino."""
    x1, y1 = centros[seta.get("sourceRef")]
    x2, y2 = centros[seta.get("targetRef")]
    corredor = y1 + 60
    borda = 40 if corredor > y2 else -40
    linha = ET.SubElement(plano, tag("bpmndi:BPMNEdge"), id=f"{seta.get('id')}_di",
                          bpmnElement=seta.get("id"))
    for x, y in [(x1, y1 + 40), (x1, corredor), (x2, corredor), (x2, y2 + borda)]:
        ET.SubElement(linha, tag("di:waypoint"), x=str(x), y=str(y))


def organizar_diagrama(xml: str) -> str:
    """Uma coluna por elemento e uma linha por raia: nada se sobrepõe."""
    raiz = ET.fromstring(xml.encode("utf-8"))
    processo = raiz.find("bpmn:process", NS)
    plano = raiz.find(".//bpmndi:BPMNPlane", NS)
    plano[:] = []  # apaga o desenho feito pela IA

    nos = ordenar_nos(processo)
    raias = processo.findall(".//bpmn:lane", NS)
    linha_do_no = {ref.text.strip(): i for i, raia in enumerate(raias)
                   for ref in raia.findall("bpmn:flowNodeRef", NS)}
    largura = len(nos) * 160 + 40

    for participante in raiz.findall(".//bpmn:participant", NS):
        desenhar_caixa(plano, participante.get("id"), 0, 0, largura + 30, len(raias or [1]) * 150)
    for i, raia in enumerate(raias):
        desenhar_caixa(plano, raia.get("id"), 30, i * 150, largura, 150)

    centros = {}
    for coluna, no in enumerate(nos):
        x, y = 130 + coluna * 160, 70 + linha_do_no.get(no, 0) * 150
        centros[no] = (x, y)
        tipo = processo.find(f"*[@id='{no}']").tag
        w, h = (36, 36) if tipo.endswith("Event") else (50, 50) if tipo.endswith("Gateway") else (100, 80)
        desenhar_caixa(plano, no, x - w // 2, y - h // 2, w, h)

    for seta in processo.findall("bpmn:sequenceFlow", NS):
        desenhar_seta(plano, seta, centros)

    return ET.tostring(raiz, encoding="unicode")