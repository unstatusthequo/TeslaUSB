#!/usr/bin/env python3
"""Run automatic cleanup only on an already mounted camera image."""

import logging
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / 'web'))

from config import GADGET_DIR
from services.cleanup_service import get_cleanup_service

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


def main():
    try:
        cleanup_service = get_cleanup_service(GADGET_DIR)
        if sys.argv[1:] == ['--check']:
            return 0 if cleanup_service.boot_cleanup_enabled() else 1
        if sys.argv[1:]:
            return 2

        result = cleanup_service.run_automatic_cleanup()
        logger.info("Deleted %d files (%s GB)", result['deleted_count'], result['deleted_size_gb'])
        for error in result['errors']:
            logger.error("%s", error)
        return 0 if result['success'] else 2
    except Exception as error:
        logger.error("Skipping boot cleanup: %s", error)
        return 2


if __name__ == '__main__':
    sys.exit(main())
