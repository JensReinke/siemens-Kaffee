# ☕ Siemens-Kaffeevollautomat startet, wenn die Alarmanlage morgens unscharf geschaltet wird

Eine Automation für [Home Assistant](https://www.home-assistant.io/): Wird die
Alarmanlage **zwischen 05:00 und 09:00 Uhr unscharf geschaltet**, schaltet sich
der Siemens-Kaffeevollautomat (Home Connect) automatisch ein. Bis du in der
Küche bist, ist er schon bereit.

## So verhält sich die Automation

- Auslöser ist das Unscharfschalten der Alarmanlage – egal ob sie vorher
  „Nacht“, „Zuhause“, „Abwesend“ o. Ä. scharf war.
- Nur von 05:00 bis 09:00 Uhr. 09:00 Uhr selbst zählt nicht mehr dazu.
- Kein Einschalten, wenn Home Assistant oder die Alarm-Integration neu startet
  oder ein Scharfschalten noch während der Ausgangsverzögerung abgebrochen
  wird.
- Ist die Kaffeemaschine schon an, passiert nichts.
- Wird morgens mehrmals unscharf geschaltet, geht die Maschine jedes Mal an,
  wenn sie gerade aus ist.

Mit dem Blueprint lassen sich außerdem Zeitfenster und Wochentage ändern sowie
zusätzliche Bedingungen (z. B. „jemand ist zu Hause“) und Aktionen (z. B. eine
Benachrichtigung aufs Handy) ergänzen.

## Voraussetzungen

- Home Assistant 2024.10 oder neuer.
- Die Kaffeemaschine ist über die Integration
  [Home Connect](https://www.home-assistant.io/integrations/home_connect/)
  eingebunden (Anleitung: [Home Connect einrichten](#home-connect-einrichten)).
  Dort hat sie einen Schalter **„Einschalter“** (englisch „Power“), z. B.
  `switch.kaffeevollautomat_einschalter` oder `switch.kaffeevollautomat_power`.
- Die Alarmanlage ist in Home Assistant eingebunden – als Alarmzentrale
  (`alarm_control_panel.…`, z. B. über die Integration des Herstellers oder
  über [Alarmo](https://github.com/nielsfaber/alarmo)) **oder** als andere
  Entität, die ihren Zustand meldet, z. B. eine Systemvariable der
  Homematic-CCU (OpenCCU/RaspberryMatic) über
  [Homematic(IP) Local](https://github.com/sukramj/homematicip_local) als
  Sensor, Auswahl oder Schalter. Dann muss nur bekannt sein, welcher Zustand
  „unscharf“ bedeutet (z. B. `Unscharf` oder `off`). Es dürfen auch mehrere
  Entitäten sein, etwa je eine Variable für Hüllschutz und Vollschutz.
  Homematic(IP) Local legt Systemvariablen standardmäßig als **deaktivierte**
  Entitäten an. Das Skript kann sie selbst aktivieren; von Hand geht es unter
  **Einstellungen → Geräte & Dienste → Entitäten**, Filter „Deaktivierte
  Entitäten anzeigen“, Entität öffnen → Zahnrad → „Aktiviert“. Oder in der
  CCU `hahm` in die Beschreibung der Systemvariable schreiben, dann wird sie
  aktiv (und schaltbar) angelegt.

Kurzer Test vorab: Schalte den „Einschalter“ der Kaffeemaschine in Home
Assistant einmal von Hand ein. Geht die Maschine an, funktioniert auch die
Automation.

## Einrichten per Skript (ein Befehl)

[`installieren.py`](installieren.py) richtet die Automation von einem Rechner
im Heimnetz aus ein – z. B. vom Mac mini. Es sucht Alarmanlage und
Kaffeemaschine selbst heraus, legt die Automation an und prüft, dass sie aktiv
ist. Es braucht nur Python 3, keine Zusatzpakete.

1. Terminal öffnen (Mac: Programme → Dienstprogramme → Terminal) und
   einfügen:

   ```bash
   curl -fsSLO https://raw.githubusercontent.com/JensReinke/siemens-Kaffee/HEAD/installieren.py
   python3 installieren.py --url http://homeassistant.local:8123
   ```

   Falls macOS fragt, ob die „Befehlszeilen-Entwicklerwerkzeuge“ installiert
   werden sollen: bestätigen und den Befehl danach noch einmal ausführen.
   Ist Home Assistant unter einer anderen Adresse erreichbar, diese bei
   `--url` eintragen.
2. Benutzername und Passwort von Home Assistant eingeben (ein Benutzer mit
   Administratorrechten). Das Skript meldet sich damit genauso an wie die
   Oberfläche und widerruft die Anmeldung am Ende wieder.
3. Findet das Skript mehrere Alarmanlagen oder mehrere Home-Connect-Geräte,
   fragt es nach, welche gemeint sind (bei der Alarmanlage auch mehrere, z. B.
   `1,2`). Ist die Alarmanlage keine Alarmzentrale (z. B. eine
   CCU-Systemvariable), fragt es außerdem, welcher Zustand „unscharf“
   bedeutet, und schlägt den aktuellen Zustand bzw. die möglichen Werte vor.
   Passende, aber deaktivierte Entitäten (so legt Homematic(IP) Local
   Systemvariablen an) bietet es zum Aktivieren an und wartet dann, bis
   Home Assistant die Integration neu geladen hat.

Ein zweiter Aufruf aktualisiert die Automation, statt sie doppelt anzulegen,
und übernimmt Alarmanlage, Zustand „unscharf“, Kaffeemaschine und Zeitfenster
aus der vorhandenen Automation sowie Licht, Dunkel-Sensor und Schwelle aus der
Licht-Automation, soweit du nichts anderes angibst. So reicht z. B.
`python3 installieren.py --licht switch.led_kaffee`, um nur das Licht zu
ergänzen, und danach `python3 installieren.py --dunkel`, um es nur noch bei
Dunkelheit zu schalten. Ist das gespeicherte Licht verschwunden und gibt es
genau einen Ersatz, übernimmt das Skript ihn von selbst. Nützliche Optionen
(`python3 installieren.py --hilfe` zeigt alle):

| Option | Wirkung |
| --- | --- |
| `--probelauf` | Löst die Automation nach dem Einrichten einmal aus – die Kaffeemaschine geht wirklich an und danach wieder aus (`--anlassen` lässt sie an). Mit `--licht` zeigt der Probelauf auch, ob das Licht mitgeht. |
| `--nur-anzeigen` | Zeigt nur, was eingerichtet würde, ändert nichts. |
| `--diagnose` | Zeigt nur, was Home Assistant über Home Connect und Hausgeräte weiß (Integrationen mit Zustand, Geräte, alle Entitäten), zur Fehlersuche. |
| `--pruefen` | Erklärt in Klartext, was die Automationen getan haben: Stand jetzt (Automation, Alarmanlage, Kaffeemaschine, Home Connect, Wächter), die letzten drei Morgen aus dem Verlauf von Home Assistant – wann die Alarmanlage unscharf wurde, ob die Automation lief, ob die Maschine anging, mit Urteil und Tipp –, das Licht mit Helligkeitssensor und die letzten Läufe aus der Ablaufverfolgung. Stimmt mit Home Connect etwas nicht oder ist die Maschine „nicht verfügbar“, stehen auch die letzten Meldungen dazu aus dem Protokoll von Home Assistant da. Ändert nichts. |
| `--tage 7` | Für `--pruefen`: so viele Morgen zurückschauen (Standard 3, höchstens 10). |
| `--protokoll` | Zeigt nur die Meldungen zu Home Connect aus dem Protokoll von Home Assistant (Fehler und Warnungen seit dem letzten Neustart, mit Fehlertext), zur Fehlersuche. Ändert nichts. |
| `--home-connect-neu-laden` | Lädt die Home-Connect-Integration in Home Assistant neu (wie dort ⋮ → Neu laden) und prüft danach wie `--pruefen`. Hilft, wenn Home Connect „Fehler beim Einrichten“ meldet und die Kaffeemaschine „nicht verfügbar“ ist. |
| `--von 6:00 --bis 10:00` | Anderes Zeitfenster. |
| `--alarmanlage …`, `--kaffeemaschine …` | Entitäts-IDs vorgeben statt suchen zu lassen; `--alarmanlage` auch mehrfach, eine deaktivierte Entität wird dabei aktiviert. |
| `--unscharf Unscharf` | Zustand, der „unscharf“ bedeutet, wenn die Alarmanlage keine Alarmzentrale ist. |
| `--licht switch.led_kaffee` | Ein Licht oder eine Steckdose an der Maschine (`light.…` oder `switch.…`) geht in einer zweiten Automation mit der Kaffeemaschine an und aus – egal ob die Automation, Home Assistant oder jemand am Gerät sie einschaltet. Ohne Wert sucht das Skript das Licht selbst: Geräte mit „Kaffee“ im Namen, neu angelegte zuerst – so übernimmt `python3 installieren.py --licht` eine ersetzte Steckdose. Eine deaktivierte Entität wird dabei aktiviert. |
| `--dunkel` | Das Licht geht nur an, wenn es dunkel ist. Ohne Wert sucht das Skript einen Helligkeitssensor (Geräteklasse „illuminance“ oder Einheit lx), bevorzugt einen aus der Küche, etwa den des Bewegungsmelders; deaktivierte Helligkeitssensoren bietet es zum Aktivieren an. Sonst `--dunkel sensor.…`. `--dunkel aus` entfernt die Bedingung wieder. |
| `--dunkel-unter 20` | Bis zu welcher Helligkeit es „dunkel“ ist (Standard 20 lx). Darüber bleibt das Licht aus bzw. geht aus, sobald es hell wird. |
| `--waechter` | Eine dritte Automation als [Wächter](#der-wächter-wenn-home-connect-die-maschine-verliert): Ist die Kaffeemaschine 30 Minuten „nicht verfügbar“, lädt sie Home Connect neu (wie `--home-connect-neu-laden`) und meldet in Home Assistant und aufs Handy, ob die Maschine wieder da ist. Morgens eine halbe Stunde vor dem Zeitfenster und abends um 20:00 Uhr prüft sie zusätzlich. `--waechter aus` entfernt den Wächter wieder. |
| `--benachrichtigen notify.mobile_app_iphone` | Für `--waechter`: welche Geräte die Meldung aufs Handy bekommen (mehrfach möglich). Ohne Angabe nimmt das Skript die Geräte mit der Home-Assistant-App – sind es mehrere, fragt es im Terminal. `keine`: Meldungen nur in Home Assistant. |
| `--getraenke --personen Jens,Nicole` | Richtet statt der Automation das [Dashboard für die Kaffeemaschine](#dashboard-für-die-kaffeemaschine) ein: Getränke wählen und anpassen, Lieblingsgetränke je Person, Bedienung, Wartung, Zähler. `--plaetze 5` gibt jeder Person fünf statt drei Plätze. |
| `--auch-in haus,wand-wohnzimmer` | Legt die Kaffeemaschine zusätzlich als Reiter in andere Dashboards (der Pfad aus der Adresszeile, `lovelace` ist die Übersicht), z. B. für Wandtablets oder das iPad. Ohne Wert zur Auswahl. Die Wahl merkt sich das Skript, `--auch-in aus` entfernt die Reiter wieder. |
| `--dashboard-zeigen haus-uebersicht` | Gibt nur den Aufbau eines Dashboards aus (Ansichten und alle Karten mit Typ), zur Fehlersuche, wenn die Kaffeemaschine nicht in der Navigationsleiste erscheint. |
| `--token …` oder `HA_TOKEN` | Langlebiger Zugangstoken statt Benutzername/Passwort (Profil → Sicherheit). |

Das Skript legt die Automation ohne Blueprint an (wie in
[`beispiele/automation_ohne_blueprint.yaml`](beispiele/automation_ohne_blueprint.yaml);
mit `--licht` zusätzlich
[`beispiele/licht_folgt_kaffeemaschine.yaml`](beispiele/licht_folgt_kaffeemaschine.yaml),
mit `--dunkel`
[`beispiele/licht_folgt_kaffeemaschine_wenn_dunkel.yaml`](beispiele/licht_folgt_kaffeemaschine_wenn_dunkel.yaml),
mit `--waechter` [`beispiele/waechter_home_connect.yaml`](beispiele/waechter_home_connect.yaml)).
Sie lässt sich danach ganz normal unter **Einstellungen → Automationen &
Szenen** bearbeiten.

Die eingebaute Tassenbeleuchtung eines Siemens-Vollautomaten lässt sich so
nicht schalten: Home Connect meldet sie nur als Zustand, nicht als
Einstellung, und auch im Gerätemenü gibt es dafür keine Option. `--licht`
ist für ein zusätzliches Licht an der Maschine gedacht, z. B. eine
LED-Leiste an einer Homematic-Schaltsteckdose.

Mit `--dunkel` geht dieses Licht nur an, wenn ein Helligkeitssensor – etwa der
Lux-Wert des Bewegungsmelders in der Küche – höchstens 20 lx meldet, und aus,
sobald es heller wird. Ausschalten folgt der Maschine immer. Liefert der
Sensor gerade keinen Wert, gilt es als dunkel, das Licht geht also wie ohne
Sensor an. Homematic-Bewegungsmelder aktualisieren die Helligkeit nur bei
Bewegung bzw. in Abständen; es zählt der zuletzt gemeldete Wert. Ist die
Helligkeit des Melders in Home Assistant deaktiviert (so legt Homematic(IP)
Local sie oft an), bietet das Skript sie zum Aktivieren an. Ältere
Homematic-Melder melden ihre Helligkeit ohne Lux-Einheit auf einer Skala
von 0 bis 255; dann gilt `--dunkel-unter` in dieser Skala.

### Der Wächter: wenn Home Connect die Maschine verliert

Geht die Maschine morgens nicht an, obwohl die Automation lief, liegt es meist
an der Verbindung: Die Home-Connect-Integration ist in Home Assistant mit
„Fehler beim Einrichten“ stehen geblieben oder die Maschine meldet sich nicht,
und der Einschalter ist „nicht verfügbar“ – Home Assistant lässt den
Einschaltbefehl dann stillschweigend fallen. Oft hilft schon, Home Connect neu
zu laden. Genau das übernimmt der Wächter (`python3 installieren.py --waechter`):

- Ist die Kaffeemaschine 30 Minuten „nicht verfügbar“, lädt er Home Connect
  neu, wartet bis zu drei Minuten und meldet das Ergebnis – in Home Assistant
  (Benachrichtigungen, die Glocke) und aufs Handy mit der Home-Assistant-App.
  Kommt die Maschine nicht wieder, steht in der Meldung, was zu tun ist (die
  Maschine kurz vom Strom trennen, in Home Assistant nach Home Connect sehen).
- Morgens eine halbe Stunde vor dem Zeitfenster und abends um 20:00 Uhr prüft
  er zusätzlich. Das fängt den Fall ab, dass Home Connect schon beim Start von
  Home Assistant stehen bleibt – dann ändert sich kein Zustand, und der erste
  Auslöser bliebe stumm.
- Kommt die Maschine nach längerer Pause von selbst wieder, meldet er auch das.
- Nachts (22 bis 7 Uhr) bleibt die Meldung in Home Assistant; aufs Handy kommt
  nichts.

Was der Wächter getan hat, zeigt `python3 installieren.py --pruefen` unter
„Letzte Läufe“.

## Dashboard für die Kaffeemaschine

```bash
python3 installieren.py --getraenke --personen Jens,Nicole
```

legt in Home Assistant ein eigenes Dashboard an – in der Seitenleiste unter dem
Namen der Maschine (z. B. „Konrad“, Symbol Kaffeetasse) – mit allem, was sich
über Home Connect bedienen lässt:

- **Die Maschine selbst**: ganz oben eine nach Fotos eines EQ900 plus gezeichnete
  Front (stilisiert, kein Foto): schwarze Glasfront mit dem Bildschirm im Stil der
  Maschine, Tastenleiste und Schriftzug mit dem Namen der Maschine, darunter
  Edelstahl mit Auslauf, Glas und Tropfgitter. Sie zeigt den Betriebszustand und
  bewegt sich: aus, bereit (die Start-Taste atmet), brüht (Kaffee läuft aus
  beiden Düsen ins Glas, Dampf steigt auf, der Fortschrittsbalken läuft), fertig,
  Achtung (Warndreieck blinkt), Störung. Im Bildschirmkopf steht wie an der
  Maschine das laufende bzw. ausgewählte Programm, daneben der Fortschritt.
  Liegt ein Wartungshinweis an, erscheint eine rote Markierung an der
  betroffenen Stelle (Wassertank, Bohnen, Tropfschale, Bildschirm). Die
  Ein/Aus-Taste der Zeichnung schaltet die Maschine, ein Tipp auf das Glas
  startet „Jetzt zubereiten“. Die Bilder stecken als SVG direkt in der
  Dashboard-Konfiguration, es braucht keine Zusatzkarten und keine Dateien auf
  dem Home-Assistant-Rechner ([`beispiele/bilder/`](beispiele/bilder/)).
- **Lieblingsgetränke je Person**: drei Plätze für jede angegebene Person
  (`--plaetze` ändert die Anzahl, höchstens fünf). **Tippen** bereitet das
  gespeicherte Getränk zu – nach der Rückfrage „Steht eine Tasse unter dem
  Auslauf?“. **Gedrückt halten** speichert die aktuelle Zusammenstellung auf
  dem Platz; die Kachel zeigt sie dann an („Cappuccino · stark · 180 ml ·
  doppelt“).
- **Getränk zusammenstellen**: alle Getränke, die die Maschine meldet (bei
  Konrad 32, vom Espresso bis zum Dead Eye), benannt wie auf ihrem Display
  (Caffè Crema, Caffè XL, Milchkaffee …), dazu Stärke, Temperatur,
  Milchanteil, Intensität (Durchflussrate), Menge in ml und „Doppelt“ für zwei
  Tassen – bei Maschinen mit zwei Bohnenbehältern oder Heißwasser-Temperatur
  auch diese. „wie an der Maschine“ und Menge 0 lassen die Einstellung der
  Maschine unangetastet; was ein Getränk nicht anbietet, wird übersprungen.
  **Jetzt zubereiten** schaltet die Maschine bei Bedarf ein, wartet, bis sie
  bereit ist, wählt das Getränk, setzt die Optionen und startet.
- **Die Maschine direkt**: Ein/Aus, Kindersicherung, Tassenwärmer (falls
  vorhanden), Zustand, Fernstart erlaubt; während ein Getränk läuft Fortschritt,
  „Fertig um“ und eine Taste „Abbrechen“. Außerdem „Sofort starten“ (das aktive
  Programm der Maschine – startet ohne Rückfrage), das ausgewählte Programm und
  dessen Optionen so, wie Home Connect sie meldet.
- **Wartung und Zähler**: Wassertank leer, Bohnenbehälter leer, Tropfschale
  voll, Entkalken, Calc'n'Clean … (Home Assistant hat diese Hinweise ab Werk
  deaktiviert – das Skript aktiviert sie) und die Zähler der Maschine. Was
  gerade anliegt, erscheint zusätzlich rot im Kopf des Dashboards.

Das Dashboard passt sich der Bildschirmbreite an: Unter dem Bild stehen drei
etwa gleich hohe Abschnitte (Lieblingsgetränke und Getränk zusammenstellen, die
Maschine direkt, Wartung und Zähler), auf dem Mac nebeneinander, auf dem iPad in
zwei Spalten, auf dem iPhone untereinander. Optionen, die das gewählte Getränk
nicht hat, und Wartungshinweise, die nicht anliegen, bleiben unsichtbar; nur
Wassertank, Bohnenbehälter und Tropfschale sind immer zu sehen. Soll die
Kaffeemaschine auch in anderen Dashboards erscheinen, etwa auf den Wandtablets
oder im Haus-Dashboard, legt `--auch-in` sie dort als Reiter ab:

```bash
python3 installieren.py --getraenke --personen Jens,Nicole --auch-in
```

zeigt die vorhandenen Dashboards zur Auswahl (mehrere möglich), merkt sich die
Wahl und erneuert die Reiter bei jedem weiteren Lauf mit. Hat ein Dashboard eine
Navigationsleiste (Navbar Card aus HACS oder eine selbstgebaute Leiste aus
Button-Cards), kommt die Kaffeemaschine auch dort als Punkt hinein, und der neue
Reiter bekommt dieselbe Leiste mit dem Kaffee-Knopf als hervorgehobenem Punkt;
findet das Skript keine, nennt es die Karten, die es gesehen hat, und
`--dashboard-zeigen` zeigt den ganzen Aufbau. Die Übersicht lässt
sich erst ergänzen, wenn sie nicht mehr automatisch erzeugt wird (Stift →
„Steuerung übernehmen“). Zeigt ein Zähler wie „Heißwasser“ eine Einheit wie
fl. oz., lässt sich das in den Einstellungen der Entität auf ml umstellen.

Dafür legt das Skript Helfer („Kaffee: Getränk“, „Kaffee: Stärke“, …,
„Lieblingsgetränk Jens 1“) und drei Skripte an: „Kaffee zubereiten“,
„Lieblingsgetränk speichern“ und „Lieblingsgetränk zubereiten“ (zum Nachlesen:
[`beispiele/kaffee_skripte.yaml`](beispiele/kaffee_skripte.yaml), das Dashboard
in [`beispiele/kaffee_dashboard.yaml`](beispiele/kaffee_dashboard.yaml)). Ein
zweiter Aufruf aktualisiert alles und lässt gespeicherte Lieblingsgetränke
stehen. Kennt Home Assistant Getränke und Optionen der Maschine noch nicht
(sie war mit Home Assistant noch nie an), bietet das Skript an, die Maschine
kurz einzuschalten und Cappuccino auszuwählen – gebrüht wird nichts, und sie
geht danach wieder aus.

Gut zu wissen:

- Die Maschine muss den **Fernstart** erlauben (Menü der Maschine →
  Home Connect → Fernstart). Sonst erklärt das Skript das in einer
  Benachrichtigung, statt ins Leere zu laufen.
- Der **Barista-Modus** der Maschine ist der Bildschirm mit sechs
  Brühparametern. Fünf davon sind über Home Connect erreichbar und im Dashboard
  einstellbar (Stärke, Menge, Milchanteil, Durchflussrate = Kontaktzeit,
  Temperatur); nur der **Mahlgrad** bleibt der Maschine selbst vorbehalten.
- **Sprache**: Gibst du die drei Skripte unter Einstellungen → Sprachassistenten
  → Freigeben für Assist frei, reicht in der App „Mach Jens’ Lieblingskaffee 1“
  oder „Cappuccino, stark, doppelt“ – auch über einen angebundenen
  KI-Assistenten.

## Einrichten mit Blueprint

1. Blueprint importieren:

   [![Blueprint in Home Assistant importieren](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2FJensReinke%2Fsiemens-Kaffee%2Fblob%2FHEAD%2Fblueprints%2Fautomation%2Fsiemens_kaffee%2Fkaffeemaschine_bei_unscharf.yaml)

   Oder von Hand: **Einstellungen → Automationen & Szenen → Blueprints →
   Blueprint importieren** und diese Adresse einfügen:

   ```text
   https://github.com/JensReinke/siemens-Kaffee/blob/HEAD/blueprints/automation/siemens_kaffee/kaffeemaschine_bei_unscharf.yaml
   ```

2. Beim Blueprint **„Kaffeemaschine an, wenn die Alarmanlage morgens unscharf
   geschaltet wird“** auf **Automation erstellen** klicken.
3. **Alarmanlage** (eine oder mehrere Entitäten) und **Kaffeemaschine**
   auswählen. Ist die Alarmanlage keine Alarmzentrale (z. B. eine
   CCU-Systemvariable), bei **Zustand „unscharf“** den passenden Wert
   eintragen. Das Zeitfenster steht schon auf 05:00 bis 09:00 Uhr.
4. Speichern – fertig.

## Einrichten ohne Blueprint

Wer lieber eine einfache Automation ohne Blueprint möchte:

1. **Einstellungen → Automationen & Szenen → Automation erstellen → Neue
   Automation erstellen**.
2. Oben rechts im Menü (⋮) **In YAML bearbeiten** wählen.
3. Den Inhalt von
   [`beispiele/automation_ohne_blueprint.yaml`](beispiele/automation_ohne_blueprint.yaml)
   einfügen.
4. Die mit `# <- anpassen` markierten Entitäts-IDs auf die eigene Alarmanlage
   und Kaffeemaschine ändern und speichern.

## Home Connect einrichten

Die Kaffeemaschine kommt über die Integration
[Home Connect](https://www.home-assistant.io/integrations/home_connect/) nach
Home Assistant. Dafür braucht es einmalig einen kostenlosen Entwicklerzugang
bei Home Connect; rechne mit etwa 15 Minuten plus Wartezeit.

1. **Entwicklerkonto anlegen:** Auf <https://developer.home-connect.com>
   registrieren. Bei der Anmeldung unter „Default Home Connect User Account for
   Testing“ die E-Mail-Adresse eintragen, mit der du dich in der
   Home-Connect-App anmeldest – **komplett in Kleinbuchstaben**, sonst
   scheitert später die Anmeldung.
2. **Anwendung registrieren:** Im Entwicklerportal **Applications → Register
   Application** mit diesen Werten:
   - Application ID: `Home Assistant` (frei wählbar)
   - OAuth Flow: `Authorization Code Grant Flow`
   - Redirect URI: `https://my.home-assistant.io/redirect/oauth`

   Danach bei der Anwendung auf **Details** klicken und **Client ID** und
   **Client Secret** notieren.
3. **15 Minuten warten, dann abmelden:** Änderungen im Entwicklerportal
   brauchen etwa 15 Minuten. Danach dort **ausloggen**. Bleibst du angemeldet,
   scheitert der nächste Schritt mit `unauthorized_client`.
4. **Adresse hinterlegen:** Auf <https://my.home-assistant.io/> muss die
   Adresse deines Home Assistant stehen, z. B. `http://homeassistant.local:8123`.
5. **Integration hinzufügen:** In Home Assistant **Einstellungen → Geräte &
   Dienste → Integration hinzufügen → „Home Connect“**, Client ID und Client
   Secret eintragen, dann bei Home Connect anmelden und den Zugriff erlauben.
6. Die Kaffeemaschine erscheint mit dem Schalter **„Einschalter“**
   (`switch.…_power` bzw. `…_einschalter`). Jetzt `installieren.py` erneut
   ausführen.

## Ausprobieren

Damit du nicht bis morgen früh warten musst: Stell das Zeitfenster der
Automation kurz so ein, dass die aktuelle Uhrzeit darin liegt. Schalte die
Alarmanlage scharf, warte, bis sie wirklich scharf ist (Ausgangsverzögerung
vorbei), und schalte sie wieder unscharf – die Kaffeemaschine sollte angehen.
Danach das Zeitfenster wieder auf 05:00 bis 09:00 Uhr zurückstellen.

Warum die Automation (nicht) gelaufen ist, zeigt ihre **Ablaufverfolgung**
(Automation öffnen → Menü ⋮ → Ablaufverfolgung) – oder in Klartext
`python3 installieren.py --pruefen`: Für jeden der letzten Morgen steht da, wann die
Alarmanlage unscharf wurde, ob die Automation lief und ob die Maschine anging, samt
Urteil (etwa „vor dem Zeitfenster unscharf geschaltet“ oder „Home Connect war nicht
verbunden“).

## Gut zu wissen

- Die Maschine spült nach dem Einschalten kurz – das Wasser landet in der
  Abtropfschale.
- Sie geht nach der in der Maschine eingestellten Zeit von selbst wieder aus.
- Damit sie sich aus der Ferne einschalten lässt, muss sie im Standby mit dem
  WLAN verbunden bleiben, darf also nicht am Netzschalter ausgeschaltet sein.
- Geht sie trotzdem nicht an: Prüfe, ob sie sich in der Home-Connect-App
  einschalten lässt. Meldet Home Assistant einen Fehler zur Fernsteuerung,
  erlaube in den Home-Connect-Einstellungen der Maschine die Fernsteuerung
  bzw. den Fernstart.
- Ist der Einschalter in Home Assistant „nicht verfügbar“, erreicht Home Connect
  die Maschine gerade nicht – die Automation läuft dann zwar, aber die Maschine
  bleibt aus. `python3 installieren.py --pruefen` zeigt, woran es liegt,
  `--home-connect-neu-laden` lädt die Integration neu, und der
  [Wächter](#der-wächter-wenn-home-connect-die-maschine-verliert) (`--waechter`)
  tut das künftig von selbst.

## Inhalt

| Datei | Zweck |
| --- | --- |
| [`blueprints/automation/siemens_kaffee/kaffeemaschine_bei_unscharf.yaml`](blueprints/automation/siemens_kaffee/kaffeemaschine_bei_unscharf.yaml) | Blueprint |
| [`beispiele/automation_ohne_blueprint.yaml`](beispiele/automation_ohne_blueprint.yaml) | Dieselbe Automation ohne Blueprint |
| [`beispiele/licht_folgt_kaffeemaschine.yaml`](beispiele/licht_folgt_kaffeemaschine.yaml) | Zweite Automation (optional): Licht an der Maschine folgt der Kaffeemaschine |
| [`beispiele/licht_folgt_kaffeemaschine_wenn_dunkel.yaml`](beispiele/licht_folgt_kaffeemaschine_wenn_dunkel.yaml) | Dieselbe zweite Automation, aber nur bei Dunkelheit (Helligkeitssensor) |
| [`beispiele/waechter_home_connect.yaml`](beispiele/waechter_home_connect.yaml) | Dritte Automation (optional): der Wächter lädt Home Connect neu, wenn die Maschine länger „nicht verfügbar“ ist, und meldet sich |
| [`beispiele/kaffee_dashboard.yaml`](beispiele/kaffee_dashboard.yaml) | Das Dashboard für die Kaffeemaschine (`--getraenke`) |
| [`beispiele/bilder/`](beispiele/bilder/) | Die animierte Zeichnung der Maschine je Betriebszustand (SVG) |
| [`beispiele/kaffee_skripte.yaml`](beispiele/kaffee_skripte.yaml) | Die drei Skripte zum Dashboard: zubereiten, Lieblingsgetränk speichern und zubereiten |
| [`installieren.py`](installieren.py) | Richtet die Automation – oder mit `--getraenke` das Dashboard – per Befehl in Home Assistant ein |
| [`tests/`](tests/) | Automatische Tests |

## Tests

Die Tests starten ein echtes Home Assistant, laden Blueprint und YAML-Variante
und spielen u. a. Uhrzeiten an den Grenzen des Zeitfensters, alle
Alarmanlagen-Zustände, Neustarts, abgebrochenes Scharfschalten und eine schon
laufende Maschine durch. `installieren.py` wird gegen den echten HTTP-Server
von Home Assistant getestet, samt Anmeldung, Gerätesuche und Probelauf; für das
Dashboard spielt eine Nachbildung der Kaffeemaschine mit allen Home-Connect-Entitäten
mit, bis hin zum Zubereiten über die angelegten Skripte. Die Tests laufen bei
jedem Push über GitHub Actions; lokal mit Python 3.14:

```bash
pip install -r requirements_test.txt
pytest
```
