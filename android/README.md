# PrintHub-App (Android)

Kleine App, die PrintHub im Vollbild zeigt (ohne Browserleiste).

- **Server-Adresse** beim ersten Start eintragen (z. B. `http://<tower>:8095`). Ändern: App-Symbol lange drücken → „Server-Adresse“,
  oder auf der Fehlerseite, wenn PrintHub nicht erreichbar ist.
- **NFC**: Tags von PrintHub (`…/assign?spool=N` oder OpenSpool-Daten mit `spool_id`) öffnen direkt die Rolle in der App.
  Im Lager lassen sich Tags in der App lesen und beschreiben – auch über http, ohne Browser-Flags.
- **Kamera / Fotos** für Uploads, **Downloads** landen im Download-Ordner.
- Links zu anderen Diensten (Spoolman, Bambuddy, Fluidd …) öffnen im Browser.

## Bauen

GitHub Actions („Android-App bauen“) baut bei jeder Änderung unter `android/` eine APK und legt sie als Release
`app-1.0.<n>` ab. Einmalig nötig: Repository-Secret **`ANDROID_KEYSTORE`** (Signierschlüssel als Base64), damit sich neue
Versionen über die alte installieren lassen. Der Schlüssel gehört nie ins Repository.
