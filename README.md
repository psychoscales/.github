# psychoscales/.github

Organization profile and shared reusable GitHub Actions workflows for PsychoScales (心尺科技) repositories.

## Shared Agent Skills CI/CD (`@v1`)

Centralized workflows and publishing scripts live here so every Agent Skills repository only needs:
- Its manifests (`clawhub.json` and/or `skillhub.json`)
- Optional suite validator (`scripts/sync-and-validate.py`)
- Two thin caller workflows (`.github/workflows/ci.yml` and `.github/workflows/release.yml`)

### Organization Secrets

Configure once in **GitHub Org Settings → Secrets and variables → Actions** and grant access to target skill repositories:
- `CLAWHUB_TOKEN` — ClawHub API token (`clh_...`) belonging to a member with publisher access on `@psychoscales`
- `SKILLHUB_TOKEN` — SkillHub community API token (`skh_...`)

### Caller Template: `.github/workflows/ci.yml`

```yaml
name: CI

on:
  push:
    branches:
      - main
  pull_request:
    branches:
      - main
  workflow_dispatch:

permissions:
  contents: read

jobs:
  skills-ci:
    uses: psychoscales/.github/.github/workflows/skills-ci.yml@v1
```

### Caller Template: `.github/workflows/release.yml`

```yaml
name: Release Skills

on:
  push:
    tags:
      - 'v*'
  workflow_dispatch:
    inputs:
      targets:
        description: Release targets
        required: false
        type: choice
        default: all
        options:
          - all
          - clawhub
          - skillhub
      version:
        description: SemVer override (defaults to manifest version)
        required: false
        type: string
      owner:
        description: Optional ClawHub publisher/org handle override
        required: false
        type: string
      skills:
        description: Comma-separated skill names (empty = all)
        required: false
        type: string
      tags:
        description: Comma-separated ClawHub dist-tags override
        required: false
        type: string
      changelog:
        description: Release changelog message
        required: false
        type: string
      skip_existing:
        description: Treat already-published ClawHub versions as success
        required: false
        type: boolean
        default: false
      dry_run:
        description: Validate and dry-run without uploading
        required: false
        type: boolean
        default: false

permissions:
  contents: read

jobs:
  release:
    uses: psychoscales/.github/.github/workflows/skills-release.yml@v1
    with:
      targets: ${{ inputs.targets || 'all' }}
      version: ${{ inputs.version || '' }}
      owner: ${{ inputs.owner || '' }}
      skills: ${{ inputs.skills || '' }}
      tags: ${{ inputs.tags || '' }}
      changelog: ${{ inputs.changelog || '' }}
      skip_existing: ${{ inputs.skip_existing == true }}
      dry_run: ${{ inputs.dry_run == true }}
    secrets: inherit
```

### Local Dry-run

```bash
python3 /path/to/.github/scripts/publish-clawhub.py \
  --repo-root /path/to/skill-repo \
  --dry-run --use-npx --require-cli

python3 /path/to/.github/scripts/publish-skillhub.py \
  --repo-root /path/to/skill-repo \
  --dry-run
```
