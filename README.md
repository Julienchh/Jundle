# Bandle FR — Blind Test Voiture (Hors-Ligne)

Jeu façon Bandle pour la chanson française : séparation IA 6 pistes (`BS-Roformer-SW`) + détection automatique du refrain sur PC GPU, puis déploiement ultra-léger en Docker sur NAS (PWA hors-ligne via Tailscale HTTPS).

## 1. Crash-test (10 morceaux)

Déposez les 10 fichiers audio de `crash-test.txt` dans `input/crash-test/`, puis lancez :

```powershell
uv run python pipeline.py input/crash-test
```

- Par défaut, la console tourne en **mode aveugle** (seul l'ID anonyme, l'année détectée et les pistes s'affichent : aucun spoil).
- L'**année de sortie originale** (pour l'indice Année et le filtre Décennies) et les tags manquants sont enrichis automatiquement via l'API iTunes FR (cache local dans `.models/year_cache.json`, désactivable avec `--no-year-lookup`).
- Utilisez `--show-titles` si vous voulez afficher les noms dans la console.
- Les extraits (boucles calées sur le temps 1 en 4/8/16 mesures, lecture *gapless* Web Audio) et `catalog.json` sont générés dans `web/data/`.

### Tester en local sur PC

```powershell
uv run python -m http.server 8080 --directory web
```

Ouvrez `http://localhost:8080` dans Chrome/Edge.

## 2. Catalogue complet (~1 000+ morceaux)

Déposez tous vos fichiers dans `inputs/` (liste dans `input.txt`), puis relancez :

```powershell
uv run python pipeline.py inputs
```

Le pipeline est **incrémental** : si vous ajoutez des morceaux plus tard et relancez la commande, seuls les nouveaux sont calculés.

### Recaler un morceau précis (optionnel)

Créez `overrides.json` à la racine du projet :

```json
{
  "a1b2c3d4e5f6": {
    "start_sec": 52.0,
    "duration_sec": 16.0,
    "order": ["bass", "other", "piano", "vocals"]
  }
}
```

(Vous pouvez aussi mettre `"exclude": true` pour retirer un titre.)

## 3. Déploiement Docker sur le NAS + Tailscale

1. Copiez le dépôt (ou `Dockerfile`, `nginx.conf`, `docker-compose.yml`, `web/` sans `web/data/`) sur le NAS.
2. Copiez le contenu généré de `web/data/` dans `./data/` sur le NAS (ex. via `robocopy` ou `rsync`).
3. Démarrez le conteneur sur le NAS :

```bash
docker compose up -d --build
```

4. Exposez en HTTPS privé sur votre tailnet pour activer le mode PWA hors-ligne :

```bash
tailscale serve --bg http://localhost:8088
```

Ouvrez l'URL `https://<votre-nas>.<votre-tailnet>.ts.net` sur votre téléphone → **Ajouter à l'écran d'accueil** → onglet **Hors-ligne** → **Télécharger 50 / 100 titres** avant de prendre la route.

## Auto-test (sans morceaux requis)

```powershell
uv run python test_pipeline.py
```
