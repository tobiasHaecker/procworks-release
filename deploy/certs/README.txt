Zertifikate für ProcWorks
=========================

Dateien in diesem Ordner sieht der ProcWorks-Server unter /certs (nur lesend).

Gebraucht wird der Ordner, wenn Ihr Mailserver ein Zertifikat Ihrer eigenen
(internen) Zertifikatsstelle verwendet. ProcWorks prüft das Zertifikat des
Mailservers; eine Zertifikatsstelle, die nur Ihr Unternehmen kennt, müssen
Sie dafür nennen:

1. Das Zertifikat der Zertifikatsstelle als PEM-Datei hier ablegen,
   zum Beispiel firmen-ca.pem
2. In deploy/.env eintragen:
   PROCWORKS_SMTP_CA_FILE=/certs/firmen-ca.pem
3. Den Stack neu erzeugen:
   docker compose -f deploy/docker-compose.full.yml up -d

Hier gehören nur Zertifikate hin (sie sind öffentlich), niemals private
Schlüssel. Ein Update lässt Ihre Dateien in diesem Ordner unberührt.
