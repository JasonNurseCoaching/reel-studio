# Reel Studio

Du sprichst ein. Das Studio schneidet Pausen und Versprecher raus, setzt Hook, Untertitel und Zooms und exportiert das fertige Reel. Alles läuft auf deinem eigenen Rechner.

## So startest du

Öffne Claude Code am Laptop und füg diesen Text ein. Claude führt dich durch den Rest.

```text
Installiere mir das Reel Studio von https://github.com/JasonNurseCoaching/reel-studio in meinen Benutzerordner. Lies darin skills/reel-studio-installieren/SKILL.md und führ mich Schritt für Schritt durch die Einrichtung.
```

![Startseite des Reel Studios](docs/studio.png)

## Das brauchst du

- Laptop mit Windows 10 oder 11 oder ein Mac ab macOS 15 (Apple- oder Intel-Chip), dazu 10 GB freier Platz. macOS 14 sollte gehen, ist aber nicht getestet
- Claude Code mit einem bezahlten Claude-Abo
- Schlüssel von AssemblyAI für die Transkription, abgerechnet nach Länge deiner Aufnahmen
- Dein Handy im selben WLAN

## Das ist drin

- Teleprompter und Upload vom Handy per QR-Code
- Automatischer Schnitt, der letzte saubere Take gewinnt
- Hook, Untertitel, Zooms und Farblook
- Korrekturen einsprechen statt klicken
- Lizenzfreie Musik per Knopfdruck: Tab „Musik“ zum Anhören, Knopf „Musik“ am fertigen Reel
- Skript-Agent, der deine Texte als Vorlage nimmt
- MCP-Server: Du steuerst das Studio direkt aus Claude

Nicht enthalten: Instagram-Statistik, Sound-Effekte, B-Roll-Erstellung.

## Was mit deinen Aufnahmen passiert

Das Video bleibt auf deinem Rechner. Der Ton geht zur Transkription an AssemblyAI in den USA, der Text an Claude. Aufnahmen mit Kunden nur mit deren Einwilligung. Deine Schlüssel und Daten liegen in `.env` und `daten/`, beide werden nie hochgeladen.

## Musik

Alle Titel in `assets/music` sind von HoliznaCC0 und stehen unter [CC0](https://creativecommons.org/publicdomain/zero/1.0/deed.de). Du darfst sie auch in Werbung und bezahlten Reels nutzen, ohne Namensnennung. Die Quelle jedes Titels steht in `assets/music/library.json`. Wähl beim Posten in Instagram keinen zweiten Song dazu: Die Musik aus der App ist für gewerbliche Reels in der Regel nicht freigegeben. Das ist keine Rechtsberatung.

## Herkunft und Lizenz

Basis ist der [claude-video-cutter](https://github.com/sebaskauf/claude-video-cutter) von Sebastian Kauffmann / SKAILE (MIT). Das Reel Studio darauf hat Jason Nurse gebaut. Alles steht unter der MIT-Lizenz (`LICENSE`), Nutzung auf eigene Verantwortung. Gesichtserkennung: YuNet (MIT, Shiqi Yu). Schrift: Inter (OFL).
