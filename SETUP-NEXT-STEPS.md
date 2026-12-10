# Local setup and GitHub connection

From Terminal, after downloading and extracting this folder into `~/Projects/career-radar`:

```bash
cd ~/Projects/career-radar
cp config/profile.example.json config/profile.json
claude
```

Inside Claude Code, verify with `/doctor` and `/status`. The project skills should be discoverable as `/clean-python-code`, `/lean-dev`, and `/sqlite-data-layer`.

Then initialize Git:

```bash
git init
git branch -M main
git status --short
git add .
git status --short
git commit -m "chore: initialize Career Radar"
```

Before committing, confirm `.env`, `config/profile.json`, and `data/career_radar.db` are not listed by `git status`.

For GitHub, create an empty **private** repository named `career-radar` (do not initialize it with a README, license, or .gitignore). Then:

```bash
git remote add origin https://github.com/YOUR_GITHUB_USERNAME/career-radar.git
git remote -v
git push -u origin main
```

Replace `YOUR_GITHUB_USERNAME` with your GitHub username.
