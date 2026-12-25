# -*- coding: utf-8 -*-
"""Backup engine. Plain Python: it never imports Odoo, so no registry is loaded and no job can start.

It runs as a separate process (``run_job.py``), so Odoo's worker time and memory limits do not cut a
long backup short.
"""
