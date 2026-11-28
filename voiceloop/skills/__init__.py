"""Skills: one file per capability. A module here that defines `SKILL = <class>` is loaded automatically.
See voiceloop/base.py for the hooks a skill can provide, and README "How to add a skill"."""
import importlib
import pkgutil


def load_skills(ctx):
    skills = []
    for mod in sorted(m.name for m in pkgutil.iter_modules(__path__)):
        cls = getattr(importlib.import_module(f"{__name__}.{mod}"), "SKILL", None)
        if cls is None or cls.name in ctx.settings.disabled_skills:
            continue
        skill = cls(ctx)
        if skill.enabled():
            skills.append(skill)
    return sorted(skills, key=lambda s: s.priority)
