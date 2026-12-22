# LEG-Platform

Ein Webportal für lokale Elektrizitätsgemeinschaften (LEG) in der Schweiz. Initiiert von der LEG Ittigen, neutral entwickelt und frei nutzbar.

## Worum es geht

In der Schweiz können sich Nachbarinnen und Nachbarn zu einer lokalen Elektrizitätsgemeinschaft zusammenschliessen und Solarstrom aus dem Quartier gemeinsam nutzen. Dafür braucht es eine einfache Möglichkeit, Mitglieder, Standorte und Messpunkte zu verwalten.

**Ziel:** eine Website, auf der sich Kundinnen und Kunden registrieren und für eine LEG anmelden, und auf der die Verwaltung der LEG einfach bleibt.

Was heute vorhanden ist:

* Registrierung und Anmeldung mit E-Mail und Passwort oder mit Passkey, Zwei-Faktor-Anmeldung für das Personal
* Kundenbereich: Profil, Gebäude, Anmeldung bei der LEG, Vertrag, Abmeldung
* Verwaltungsbereich für das Personal: Personen, Standorte, Messpunkte, LEGs, Vorgänge und Verträge, PDF-Druck
* Adressvorschläge aus dem amtlichen Gebäudeadressverzeichnis von swisstopo
* Portaleinstellungen (Logo, Farben) und Sicherheitsfunktionen wie Sicherheitsprotokoll und Prüfung auf bekannte Schwachstellen
* Oberfläche auf Schweizerdeutsch, Französisch, Italienisch und Englisch, auch für das Handy ausgelegt

Noch nicht enthalten sind unter anderem Abrechnung, Rechnungen und Energiedaten. Den genauen Stand zeigt [docs/STATUS.md](docs/STATUS.md) (englisch).

Jede Gemeinde betreibt ihre eigene, unabhängige Instanz aus demselben Code mit eigener Konfiguration (Name, Logo, Farben).

![Anmeldeseite des Portals der LEG Ittigen](docs/images/login.png)

## Ausprobieren

Die Testumgebung (Stage) der LEG Ittigen steht zum Experimentieren offen:

**<https://stage.leg-ittigen.ch>**

Sie können sich dort registrieren und den Kundenbereich ausprobieren.

> **Achtung:** Die Stage ist eine Testumgebung. Alle Daten können jederzeit und ohne Rückmeldung gelöscht werden. Bitte keine vertraulichen Daten eingeben. E-Mails (zum Beispiel der Bestätigungslink bei der Registrierung) werden wirklich verschickt.

## Installation

Das Portal läuft auf einem eigenen Linux-Server. Grob braucht es:

1. einen Server mit Ubuntu, einer eigenen Domain und SSH-Zugang
2. MariaDB als Datenbank
3. das Portal selbst (Python und Django) in einer virtuellen Umgebung
4. nginx als Webserver mit HTTPS-Zertifikat
5. systemd-Dienste für Webserver, Mail-Versand, Adressimport und geplante Aufgaben
6. einen Mail-Versand über Microsoft Graph oder SMTP

Beim ersten Start richtet sich das Portal selbst ein: Datenbank-Tabellen, erstes Administratorkonto und Adressverzeichnis.

Alle Schritte im Detail stehen im Runbook [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md), die Konfiguration in [docs/INSTALLATION.md](docs/INSTALLATION.md). Für die lokale Entwicklung unter Windows gibt es [docs/STARTUP.md](docs/STARTUP.md). Alle drei sind englisch.

### Beispiel: ein kleiner VPS

Die LEG Ittigen betreibt Stage und Produktion zusammen auf einem einzigen kleinen virtuellen Server von Infomaniak, einem **VPS Lite** mit 1 vCPU, 2 GB RAM, 19 GB Speicher und Ubuntu. Für eine einzelne Instanz reicht das gut; zwei Instanzen brauchen sorgfältige Planung beim Speicherplatz (Details im Runbook, Abschnitt 2.6).

Zum Einstieg: [Infomaniak VPS Lite](https://www.infomaniak.com/de/hosting/vps-lite). Andere Anbieter mit Ubuntu-Server funktionieren genauso.

## Für Entwicklerinnen und Entwickler

Code und Dokumentation sind englisch. Einstieg:

* [docs/STATUS.md](docs/STATUS.md): Stand, nächste Schritte, Voraussetzungen vor einer Inbetriebnahme
* [AGENTS.md](AGENTS.md) und [CONDUCT.md](CONDUCT.md): verbindliche Regeln, auch für KI-Agenten
* [docs/SECURITY.md](docs/SECURITY.md): Sicherheitsrichtlinie
* [docs/DECISIONS.md](docs/DECISIONS.md): alle Entscheidungen mit Quellen

## Lizenz

BSD-3-Clause, wie Django ([LICENSE](LICENSE)). Abhängigkeiten behalten ihre eigenen Lizenzen ([docs/THIRD_PARTY_LICENSES.md](docs/THIRD_PARTY_LICENSES.md)).
