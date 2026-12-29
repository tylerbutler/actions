# List available recipes
default:
    @just --list

# Upgrade and re-pin action references, including major versions
ratchet-upgrade:
    mise exec -- ratchet upgrade .github/workflows/*.yml */action.yml
