"""Общая фильтрация окружения для bootstrap-процессов.

Делегирует в ``app.runtime``; имена сохранены для существующих импортов.
"""
from app.runtime import BASE_ENV_PREFIXES, filtered_env

__all__ = ['BASE_ENV_PREFIXES', 'filtered_env']
