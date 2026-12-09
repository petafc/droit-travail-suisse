# Droit du travail en Suisse

A free, open website that gathers official sources and plain-language guides on Swiss and Geneva employment law, starting with the hospitality sector (CCNT).

The site content is written in French. Code, configuration and this README are in English.

## Goals

1. **Now:** one place listing official legal sources (federal laws, the CCNT, Geneva rules, court decisions) with short practical guides.
2. **Next:** add more sectors, cantons and guides.
3. **Later:** an AI assistant that answers questions by retrieving the relevant articles from official sources and always citing them.

## Run the site locally

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
mkdocs serve
```

Then open http://127.0.0.1:8000 in your browser. The page reloads automatically when you edit a file in `docs/`.

## Publish on GitHub Pages

1. Create a public repository named `droit-travail-suisse` on GitHub.
2. In `mkdocs.yml`, replace `YOUR-GITHUB-USERNAME` with your GitHub username (two places).
3. Push the files to the `main` branch.
4. The workflow in `.github/workflows/deploy.yml` builds the site and pushes it to the `gh-pages` branch.
5. In the repository, go to **Settings > Pages**, choose **Deploy from a branch**, select `gh-pages` and `/ (root)`, then save.
6. The site is live at `https://YOUR-GITHUB-USERNAME.github.io/droit-travail-suisse/` after a minute or two.

## Project structure

```
droit-travail-suisse/
├── mkdocs.yml                 # Site configuration and navigation
├── requirements.txt           # Python dependencies
├── .github/workflows/deploy.yml
└── docs/
    ├── index.md               # Home page
    ├── lois-federales.md      # Federal laws (CO, LTr, OLT, CPC...)
    ├── ccnt-restauration.md   # Hospitality collective agreement
    ├── geneve.md              # Geneva-specific rules
    ├── jurisprudence.md       # Court decisions
    ├── frontaliers.md         # Cross-border workers and unemployment
    ├── aide.md                # Unions, legal clinics, authorities
    ├── a-propos.md            # About, disclaimer, copyright
    └── fiches/                # Practical guides
        ├── licenciement.md
        ├── heures-sup.md
        └── prudhommes.md
```

## Content rules

- Every legal statement links to an official source (Fedlex, SECO, ge.ch, justice.ge.ch, l-gav.ch...).
- Swiss laws and court decisions are not protected by copyright (art. 5 of the Federal Act on Copyright), so their text can be quoted freely. For brochures and the CCNT booklet, link to the source instead of copying it.
- Each page shows the date it was last checked, because laws and amounts (for example the Geneva minimum wage) change.

## Disclaimer

This site provides general legal information, not legal advice. For a specific case, contact a union, a legal clinic or a lawyer.
