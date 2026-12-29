---
name: reel-studio-installieren
description: Installiert das Reel Studio (Teleprompter, Handy-Upload per QR, automatischer Schnitt, Untertitel, Hook, Export) auf dem eigenen Rechner, richtet Profil und MCP-Server ein und führt bis zum ersten fertigen Reel. Auch zum Reparieren, Prüfen und Aktualisieren. Nutzen bei "Reel Studio installieren", "Reel Studio einrichten", "Reel Studio geht nicht", "Reel Studio aktualisieren".
---

# Reel Studio installieren

Du führst eine Person ohne Technik-Vorwissen durch die Einrichtung. Erkläre jeden Schritt in einem Satz, bevor du ihn ausführst. Melde einen Schritt erst als erledigt, wenn seine Prüfung bestanden ist. Fehlermeldungen zeigst du im Wortlaut.

**Grenzen**
- Programme (Python, ffmpeg) installierst du nur nach einem Ja. Du änderst nichts außerhalb des Studio-Ordners, außer dem MCP-Eintrag in Schritt 6 und der Skill-Kopie in Schritt 8, beides nach einem Ja.
- API-Schlüssel gehören nie in den Chat. Die Person trägt sie selbst in `.env` ein. Du gibst die Datei nie aus.
- Du veröffentlichst nichts.

Liegt das Studio noch nicht auf dem Rechner: `git clone https://github.com/JasonNurseCoaching/reel-studio` im Benutzerordner. Fehlt git, lade `https://github.com/JasonNurseCoaching/reel-studio/archive/refs/heads/main.zip` und entpacke es dort.

`ROOT` ist der Ordner mit `setup.py`. Alle Befehle laufen dort. `PYTHON` ist ein vorhandenes Python (Windows `py` oder `python`, Mac `python3`). Fehlt Python ganz, installiere es zuerst wie in Schritt 1.

## 1. Voraussetzungen
`PYTHON setup.py check` ändert nichts und nennt zu jedem fehlenden Teil den Installationsbefehl. Frag nach, installiere, prüf erneut.
- Windows: Für ffmpeg und Python danach ein neues Terminal öffnen. Kein Python aus dem Microsoft Store.
- Mac mit Intel-Chip: ohne Homebrew. Python kommt als Paket von python.org (die Person installiert es selbst per Doppelklick), ffmpeg lädt `setup.py ffmpeg` nach einem Ja in den Studio-Ordner.
- Mac mit Apple-Chip: ab macOS 14 (gilt auch für Intel). Fehlt `brew`, verweise auf brew.sh: Die Person führt den Befehl von dort selbst im Terminal aus, weil er nach dem Mac-Passwort fragt. Fragt der Mac bei `python3` nach den „Command Line Tools“, installieren lassen. Sag ehrlich: Das Studio ist auf Windows im Einsatz. Auf Macs mit Apple- und Intel-Chip ab macOS 15 ist es automatisch getestet (Aufnahme bis fertiges Reel). Nicht getestet sind macOS 14, der Handy-Upload auf dem Mac und die Firewall-Abfrage.
- Linux: nicht getestet. Nur auf ausdrücklichen Wunsch weitermachen.

Der Ordner muss dauerhaft liegen bleiben. Liegt er in Downloads oder in einem Cloud-Ordner (OneDrive, iCloud), schlag vorher einen anderen Platz vor.

## 2. Installieren
`PYTHON setup.py install`, dann `PYTHON setup.py modell`. Lass für beide zusammen bis zu 10 Minuten Zeit.

## 3. Transkription
Erkläre: Das Studio schickt den **Ton** jeder Aufnahme an AssemblyAI (USA), damit Versprecher und Wiederholungen erkannt werden. Den **Text** bekommt Claude für die Auswahl der Takes. Das Video bleibt auf dem Rechner. Aufnahmen mit Kunden oder Patienten nur mit deren Einwilligung.

Dann: Konto auf assemblyai.com anlegen, Schlüssel im Dashboard kopieren, in `ROOT/.env` hinter `AAI_KEY=` einfügen, speichern. Aktuelle Preise schlägst du nach, statt sie zu schätzen. Öffne die Datei für die Person im Editor. Prüfung: `PYTHON setup.py key`.

## 4. Profil
Frag nacheinander und schreib die Antworten nach `daten/studio-profil.json`:
1. Vorname (`name`)
2. Für wen sind die Reels? (`zielgruppe`), dazu leitest du 10 bis 20 Wortteile ab, an denen man diese Zielgruppe erkennt (`zielgruppen_woerter`)
3. Welches Wort sollen Leute kommentieren? (`stichwort`, ein Wort) und falls gewünscht ein eigener Aufruf (`cta`)
4. Markenfarbe als Hex-Wert (`akzentfarbe`)

`haut_helligkeit` bleibt `null`.

Dann `daten/stimme.md`: Lass dir zwei bis drei echte Texte oder Transkripte geben und füll die Abschnitte daraus. Erfinde nichts, leere Abschnitte sind erlaubt. Zeig das Ergebnis und lass es bestätigen.

## 5. Starten
`PYTHON setup.py start`, dann `http://127.0.0.1:8770` öffnen lassen.
- Windows fragt eventuell nach der Firewall: **Private Netzwerke** erlauben, öffentliche nicht. Sonst funktioniert der Handy-Upload nicht.
- Der Mac fragt eventuell, ob Python eingehende Verbindungen annehmen darf: **Erlauben**. Versehentlich abgelehnt: Systemeinstellungen > Netzwerk > Firewall > Optionen.
- Handy und Rechner müssen im selben WLAN sein. Gäste-WLANs blockieren das oft.
- Später startet ein Doppelklick auf `studio-starten.cmd` (Windows) oder `studio-starten.command` (Mac) das Studio.

## 6. MCP verbinden
`PYTHON setup.py mcp` gibt den Befehl aus. Zeig ihn, hol ein Ja, führ ihn aus. Prüfung: `claude mcp list` zeigt `reel-studio` als verbunden. Die Werkzeuge erscheinen nach einem Neustart von Claude Code.

## 7. Gesamtprüfung
`PYTHON setup.py test`. Jede Zeile muss `OK` sein. Behebe, was fehlt, und wiederhole.

## 8. Das erste Reel
1. Im Studio „Skript einfügen“, drei kurze Sätze, einer pro Zeile.
2. „Vom Handy hochladen“, QR-Code mit der Handy-Kamera scannen, Video wählen. Beim Filmen: hochkant, 4K, HDR aus. Jeden Satz sagen, kurz Pause. Versprochen? Satz einfach nochmal, der letzte saubere Take gewinnt.
3. Vorschau ansehen, bei Bedarf „Korrektur einsprechen“, dann „Final exportieren“.
4. Auf Wunsch „Musik“ drücken, dann „Passende Musik drunterlegen“. Die Fassung mit Musik heißt `final_musik.mp4`. Die Titel sind CC0, auch für gewerbliche Reels.

Fertig bist du erst, wenn `daten/content/reels/<id>/final.mp4` existiert und die Person das Video gesehen hat.

Biete danach an, diesen Skill nach `~/.claude/skills/reel-studio-installieren/` zu kopieren und am Ende der Kopie den echten Pfad von `ROOT` zu ergänzen. Dann reicht später „Reel Studio reparieren“.

## Wenn etwas nicht geht
| Problem | Lösung |
|---|---|
| Studio startet nicht | `work/reel_server.log` lesen |
| Handy lädt die Seite nicht | gleiches WLAN? Firewall für private Netzwerke? VPN aus? |
| Schnitt bricht ab | `work/reel-<id>/reel.log`, letzte Zeilen. Oft Schlüssel oder Guthaben: `setup.py key` |
| „Takes nur per Wortvergleich gewählt“ | Claude war nicht erreichbar: `claude` im Terminal starten und anmelden |
| Farben flau, Kopf nicht im Bild | HDR am Handy ausschalten, Gesicht frontal und gut beleuchtet |
| Port 8770 belegt | `REEL_PORT` setzen, z. B. auf 8780, bei start, mcp und test gleich |

## Aktualisieren
Mit git: `setup.py stop`, `git pull`, `setup.py install`, `setup.py start`, `setup.py test`. Profil, Reels und `.env` bleiben erhalten. Ohne git: neues Zip in einen neuen Ordner entpacken, `daten/`, `work/` und `.env` aus dem alten Ordner **kopieren**, dann Schritt 2, 6 und 7 wiederholen (alten MCP-Eintrag vorher mit `claude mcp remove reel-studio` lösen). Den alten Ordner löscht die Person selbst, wenn alles läuft.

## Optional
Der Knopf „Posten“ braucht eigene Zugänge für Buffer und Cloudflare R2 in `.env`. Ohne sie lädt die Person `final.mp4` selbst hoch, mit Musik `final_musik.mp4`.
