# -*- coding: utf-8 -*-
"""`python -m model_accounts …` = `bin/model-accounts …`(`model_accounts.cli`)。"""
import sys

from model_accounts.cli import main

sys.exit(main(sys.argv[1:]))
