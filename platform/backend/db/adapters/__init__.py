# SPDX-License-Identifier: MPL-2.0
"""

Database adapters package

Provides implementations for different database providers

"""

from .base import IDatabaseAdapter

from .postgres_adapter import PostgreSQLAdapter

__all__ = ["IDatabaseAdapter", "PostgreSQLAdapter"]
