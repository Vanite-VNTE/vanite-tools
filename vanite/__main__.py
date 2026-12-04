import sys

from .cli import miner, wallet
from .desktop import main as desktop
from .explorer import main as explorer


def main():
    apps = {"desktop": desktop, "miner": miner, "wallet": wallet, "explorer": explorer}
    if len(sys.argv) < 2 or sys.argv[1] not in apps:
        print("Usage: python -m vanite {desktop,miner,wallet,explorer} [options]")
        return 0 if len(sys.argv) == 2 and sys.argv[1] in ("--help", "-h") else 2
    app = sys.argv.pop(1)
    sys.argv[0] = "vanite-" + app
    apps[app]()
    return 0


if __name__ == "__main__":
    sys.exit(main())
