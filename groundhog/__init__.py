"""groundhog — stop your AI companion from living the same day twice."""

from .budget import ConstraintBudget, BudgetResult
from .composer import Composer
from .extract import extract, STOPWORDS
from .facts import Fact, Probe, freshest
from .ledger import Ledger, DEFAULT_COOLDOWNS
from .wheel import Genre, Wheel, days_this_week, day_seed, week_seed, scale_limit

__version__ = "0.1.0"

__all__ = [
    "Composer",
    "Ledger", "DEFAULT_COOLDOWNS",
    "ConstraintBudget", "BudgetResult",
    "Genre", "Wheel", "days_this_week", "day_seed", "week_seed", "scale_limit",
    "Fact", "Probe", "freshest",
    "extract", "STOPWORDS",
]
