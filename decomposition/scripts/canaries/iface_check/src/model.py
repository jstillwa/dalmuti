"""Known-bad entity layer for the iface_check canary. req~data.model~1

Planted defect 3: `data.model` is an entity node whose only tagged file
defines a class with no annotated field, so the entity has no shape.
"""


class Deck:
    pass
