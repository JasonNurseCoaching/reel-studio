"""Script outline and reel formats for the script agent. Edit freely: this is your content strategy."""
from studio_profil import fill

SKELETON = fill("""Reel-Gerüst (30 bis 45 Sekunden Sprechtext):
1. Hook: ein Problem in einem Satz, auch als Text im Bild.
2. Offene Schleife: eine Frage oder Behauptung, die erst am Ende aufgelöst wird.
3. Zwei bis drei konkrete Bilder aus dem Alltag der Zielgruppe.
4. Lösung: ein Schritt, der heute machbar ist.
5. Schleife schließen, dann genau ein Aufruf: "§CTA§".
Zielgruppe: §ZIELGRUPPE§.
Verboten: erfundene Zahlen, Erlebnisse und Ergebnisse, Garantien, Heilversprechen, Namen von Kunden.""")

FORMATS = {
    "standard": {"label": "Standard-Gerüst", "typ": "lern", "brief": SKELETON},
    "wende": {"label": "Vorher, Wende, Nachher (eigene Geschichte)", "typ": "zeig", "brief": fill(
        "FORMAT eigene Geschichte: Ich-Perspektive. Satz 1 zeigt den Tiefpunkt als konkretes Bild, dann die eine "
        "Entscheidung, dann das Ergebnis, dann was sich dadurch verändert hat. Nur Geschichten, die in stimme.md "
        "stehen oder im Thema genannt sind. In notizen.md: welches erste Bild §NAME§ dafür filmen soll.")},
    "alltag": {"label": "Ein Moment aus meinem Alltag", "typ": "zeig", "brief": fill(
        "FORMAT Alltag: §NAME§ spricht mitten in einer echten Situation, kein Intro. Ein Moment, eine Erkenntnis für "
        "§ZIELGRUPPE§, 20 bis 35 Sekunden. In notizen.md: Drehort und 3 bis 5 kurze Zwischenschnitte.")},
    "konter": {"label": "Konter: Alle sagen X, stimmt so nicht", "typ": "lern", "brief": (
        "FORMAT Konter: Satz 1 nennt einen verbreiteten Rat, Satz 2 widerspricht. Danach Begründung mit Beleg oder "
        "eigener Erfahrung und ein Schritt für heute. Keine Namen anderer Anbieter.")},
    "frage": {"label": "Frage aus der Community beantworten", "typ": "lern", "needs_topic": True, "brief": (
        "FORMAT Community-Frage: Das Thema ist eine echte Frage, ohne Namen. Sie steht wörtlich als hook, Satz 1 "
        "beantwortet sie sofort, dann Begründung und ein Schritt für heute.")},
    "beweis": {"label": "Kunden-Ergebnis", "typ": "arbeit", "brief": (
        "FORMAT Kunden-Ergebnis: Einstieg mit dem Ergebnis, dann Ausgangslage und was gemacht wurde. Nur Fakten aus "
        "dem Thema oder aus stimme.md, Namen nur mit Freigabe. Die Caption sagt, dass Ergebnisse individuell sind.")},
}
