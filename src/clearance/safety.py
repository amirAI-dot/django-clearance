"""
The safety rules: whoever manages access cannot give themselves everything.

The admin site manages access, so a person given ``permission_edit`` to look
after bundles must not be able to make a bundle of every permission and give
it to themselves - or to a colleague who gives it back. Four rules, each
closing a way round the others:

* **Never your own.** Nobody changes their own access, or a bundle they hold.
* **Never what you do not hold.** Putting a permission in a bundle, giving a
  bundle holding it, or granting it is handing it on, and somebody without
  it has nothing to hand on.
* **Never a wider scope than yours.** Handing on ``order_edit`` in ``all``
  while holding it only in ``branch`` would widen it - unless you hold it in
  ``all`` yourself. And a scope of the person's own - "their branch" - is
  another branch for somebody of another: handed to them, it reaches only
  rows it reaches for you, or it is refused.
* **Never nobody left to manage.** A change after which no working account
  but the superuser holds ``permission_edit`` is refused.

The superuser, and the system acting with no person behind it, are bound by
the last rule only.
"""

from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Final, cast

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied
from django.db.models import Q, QuerySet
from django.utils.translation import gettext_lazy as _

from clearance.conf import clearance_settings
from clearance.grants import KEPT_PREFIX, Scope, grants_given, grants_of, groups_lookup
from clearance.limits import limits
from clearance.models import Declared, PermissionRevocation
from clearance.protocols import User
from clearance.querysets import EVERY_ROW, rows_in_scopes

#: The permissions to manage access, by what they let a person do.
MANAGE: Mapping[str, str] = {
    'view': 'clearance.permission_view',
    'create': 'clearance.permission_create',
    'edit': 'clearance.permission_edit',
    'delete': 'clearance.permission_delete',
    'ceiling': 'clearance.role_ceiling_edit',
}


#: What somebody without a permission to manage access is told.
_REFUSALS: Mapping[str, Any] = {
    'view': _('You may not view access.'),
    'create': _('You may not create access.'),
    'edit': _('You may not edit access.'),
    'delete': _('You may not delete access.'),
    'ceiling': _("You may not change a role's ceiling."),
}


class AccessRefused(PermissionDenied):
    """
    A change to access the safety rules refuse, saying which rule - ``rule``,
    for code - and why, in the language of whoever is refused.
    """

    def __init__(self, rule: str, message: object) -> None:
        super().__init__(str(message))
        self.rule = rule


class SafetyRules:
    """The rules, for one actor. ``None`` is the system, acting with no person."""

    def __init__(self, actor: User | None) -> None:
        self.actor = actor

    @property
    def unbound(self) -> bool:
        """The superuser and the system answer only to the last rule."""
        return self.actor is None or bool(getattr(self.actor, 'is_superuser', False))

    def require_may(self, change: str) -> None:
        """The actor holds the permission to ``view``, ``create``, ``edit`` or ``delete`` access."""
        if self.unbound:
            return

        actor = self.actor
        assert actor is not None

        if not (actor.is_authenticated and actor.is_active and actor.has_perm(MANAGE[change])):
            raise AccessRefused('may_not_manage', _REFUSALS[change])

    def require_not_own(self, person: object) -> None:
        if self.unbound:
            return

        if getattr(person, 'pk', None) == getattr(self.actor, 'pk', None):
            raise AccessRefused('own_access', _('Nobody changes their own access.'))

    def require_not_declared(self, kind: str, key: str) -> None:
        """
        What the ``ACCESS`` file owns is changed there - by anybody, the
        superuser too. Only the system, syncing the file, changes it here.
        """
        if self.actor is not None and Declared.holds(kind, key):
            raise AccessRefused(
                'declared',
                _('The %(kind)s %(key)r is declared in code: change it there.')
                % {'kind': dict(Declared.KIND_CHOICES).get(kind, kind), 'key': key},
            )

    def require_not_held(self, bundle: Group) -> None:
        """A bundle the actor was given, or starts with by what they are, is not theirs."""
        if self.unbound:
            return

        assert self.actor is not None
        holders: Any = bundle.user_set
        given = holders.filter(pk=getattr(self.actor, 'pk', None)).exists()

        if given or limits().starting_bundles(self.actor).filter(pk=bundle.pk).exists():
            raise AccessRefused('own_bundle', _('Nobody changes a bundle they hold themselves.'))

    def require_holds(self, grants: Mapping[str, Scope], people: Iterable[Any] = ()) -> None:
        """
        The actor holds every permission in ``grants``, each with that scope or
        ``all`` - and, handing them to ``people``, reaches every row each scope
        would reach for each of them.

        A scope held by name is the same rows only when it reaches the same for
        anybody. "Their branch", handed by somebody of one branch to somebody
        of another, reaches the other branch: rows its giver never reached. So it
        is asked of every person it is handed to - one query each - and refused
        unless the rows it reaches for them are rows it reaches for the actor.
        """
        if self.unbound:
            return

        assert self.actor is not None
        held = grants_of(self.actor)
        missing, wider, further = [], [], []
        no_scope = _('no scope')
        receivers: list[Any] | None = None
        same: _SameRows | None = None

        for permission, scope in sorted(grants.items()):
            scopes = held.scopes(permission)

            if scopes is None:
                missing.append(permission)
                continue

            if EVERY_ROW in scopes:
                continue

            if scope not in scopes:
                wider.append(f'{permission} ({scope or no_scope})')
                continue

            # The same scope by name: the same rows only if it reaches the same for anybody.
            receivers = list(people) if receivers is None else receivers
            same = (same or _SameRows()) if receivers else None

            if same is None or same.for_anybody(permission, scope):
                continue

            model = same.models[permission]
            assert model is not None  # a scope of no model reaches the same for anybody
            rows = model._default_manager.all()
            mine = rows_in_scopes(rows, scopes, self.actor).values('pk')

            if any(
                rows_in_scopes(rows, (scope,), person).exclude(pk__in=mine).exists()
                for person in receivers
            ):
                further.append(f'{permission} ({scope or no_scope})')

        if missing:
            raise AccessRefused(
                'not_held',
                _('You cannot give a permission you do not hold: %(permissions)s.')
                % {'permissions': ', '.join(missing)},
            )

        if wider:
            raise AccessRefused(
                'scope_not_held',
                _(
                    'You cannot give a permission with a scope you do not hold it with: '
                    '%(permissions)s.'
                )
                % {'permissions': ', '.join(wider)},
            )

        if further:
            raise AccessRefused(
                'scope_reaches_further',
                _(
                    'You cannot give a permission with a scope that reaches rows for them '
                    'you do not reach yourself: %(permissions)s.'
                )
                % {'permissions': ', '.join(further)},
            )

    @contextmanager
    def keeping_somebody_managing(self) -> Iterator[None]:
        """
        Refuses the change, inside its transaction, if it leaves nobody to manage access.

        The permission's row is locked first, so two such changes made at once
        wait their turn: each of two administrators taking it from the other
        would otherwise see the other still holding it, and both would go
        through. A database that writes one at a time ignores the lock.
        """
        app_label, _dot, codename = MANAGE['edit'].partition('.')
        list(
            Permission.objects.select_for_update()
            .filter(content_type__app_label=app_label, codename=codename)
            .values_list('pk', flat=True)
        )
        somebody_could = somebody_holds(MANAGE['edit'])

        yield

        if somebody_could and not somebody_holds(MANAGE['edit']):
            raise AccessRefused(
                'nobody_left',
                _(
                    'After this nobody but the superuser could manage access. '
                    'Give somebody else permission_edit first.'
                ),
            )


def outranks(person: object, actor: object) -> bool:
    """
    Whether ``person``'s account holds anything ``actor`` does not: the
    superuser's flag, or a permission - or a wider scope of one.

    Changing an account is holding it: whoever sets its password signs in
    with it. So an account is changed or deleted only by somebody holding at
    least what it holds - never one that would hand them more. A scope held
    by both counts only when it reaches the same rows for anybody: holding
    "their branch" is not holding somebody else's. A switched-off account
    counts by what switching it on would give back. Nobody outranks
    themselves, and nobody outranks the superuser.
    """
    if getattr(person, 'pk', None) == getattr(actor, 'pk', None):
        return False

    if getattr(actor, 'is_superuser', False) and getattr(actor, 'is_active', False):
        return False

    if getattr(person, 'is_superuser', False):
        return True

    held = grants_of(cast(User, actor))
    same: _SameRows | None = None

    for permission, scopes in grants_given(cast(Any, person)).items():
        mine = held.scopes(permission)

        if mine is None:
            return True

        if EVERY_ROW in mine:
            continue

        if not scopes <= mine:
            return True

        # The same scope by name is the same rows only when it reaches the same
        # for anybody: "their branch" is another branch for somebody of another.
        same = same or _SameRows()

        if not all(same.for_anybody(permission, scope) for scope in scopes):
            return True

    return False


class _SameRows:
    """
    Which scopes reach the same rows whoever holds them - read in three
    queries, once, when two people hold a permission in the same scope by name.

    ``all`` does, and so does a rule scope comparing with constants only. A
    scope in code is handed the person, and a rule comparing with something
    of the person's reads it: each reaches other rows for another person.
    """

    def __init__(self) -> None:
        from clearance.fields import Protection
        from clearance.models import ScopeCondition

        self.models = {
            f'{row.content_type.app_label}.{row.codename}': row.content_type.model_class()
            for row in Permission.objects.select_related('content_type')
        }
        self.of_the_person = set(
            ScopeCondition.objects.filter(source='person').values_list(
                'rule__content_type__app_label', 'rule__content_type__model', 'rule__code'
            )
        )
        self.protection = Protection.load()

    def for_anybody(self, permission: str, scope: Scope) -> bool:
        from clearance.querysets import ScopedQuerySet

        model = self.models.get(permission)

        if model is None or self.protection.owns(model, permission):
            return True  # of no model any more, or a field's: no rows to differ by

        rows: Any = model._default_manager.all()
        scoped = isinstance(rows, ScopedQuerySet)

        if scope is None:
            scope = rows.default_scope if scoped else EVERY_ROW

        if scope is None or scope == EVERY_ROW:
            return True

        if scoped and scope in rows.scopes:
            return False

        meta = model._meta
        return (meta.app_label, meta.model_name, scope) not in self.of_the_person


#: Where the fields of their own a person may not write are kept on them once read.
_OWN_FIELDS = f'{KEPT_PREFIX}own_fields'


def own_fields(user: object) -> frozenset[str]:
    """
    The fields of ``user``'s own account that say which rows they reach: the
    ones a rule scope reads as the person's - "the loans of the person's
    region" reads ``region`` - and the ones the project names in
    ``PERSON_FIELDS`` for its code scopes, which the library cannot read.

    Writing one on their own account is changing their own access, which
    nobody does; somebody else who may change the account does it. Read once
    per request, in one query. The superuser reaches every row already.
    """
    from clearance.models import ScopeCondition

    if getattr(user, 'is_superuser', False) or not getattr(user, 'is_authenticated', False):
        return frozenset()

    kept: frozenset[str] | None = getattr(user, _OWN_FIELDS, None)

    if kept is None:
        paths = ScopeCondition.objects.filter(source='person').values_list('person', flat=True)
        read = {path.partition('__')[0] for path in paths if path}
        kept = frozenset(read | clearance_settings.person_fields())
        setattr(user, _OWN_FIELDS, kept)

    return kept


#: What a person's access is made of, on the user model: changed through ``AccessService`` only.
ACCESS_FIELDS: Final = ('groups', 'user_permissions')


def access_fields(user: object, model: type[Any]) -> frozenset[str]:
    """
    The fields of ``model`` that are somebody's access rather than something
    about them - none, unless ``model`` is the user model.

    The bundles and permissions given are changed through ``AccessService``
    only, under the safety rules, by everybody: written as a field they would
    pass round every one of those rules. The superuser's flag, and the fields
    roles are read from, are written by the superuser alone: whoever writes
    one gives a person everything, or a role. Every door asks this - the
    admin site, the API, a form - so none is the way round the others.
    """
    if not (isinstance(model, type) and issubclass(model, get_user_model())):
        return frozenset()

    names = {*ACCESS_FIELDS}

    if not (getattr(user, 'is_superuser', False) and getattr(user, 'is_active', False)):
        names |= {'is_superuser', *limits().person_fields()}

    return frozenset(names) & {field.name for field in model._meta.get_fields()}


def is_own_account(user: object, obj: object) -> bool:
    """Whether ``obj`` is the account ``user`` is signed in with."""
    key = getattr(obj, 'pk', None)
    return key is not None and isinstance(obj, get_user_model()) and key == getattr(user, 'pk', 0)


def somebody_holds(permission: str) -> bool:
    """
    Whether any working account but the superuser holds ``permission`` -
    each one found asked as the backend would, so a ceiling counts.
    """
    return any(person.has_perm(permission) for person in holders_of(permission).iterator())


def holders_of(permission: str, *, is_active: bool | None = True) -> 'QuerySet[Any]':
    """
    The working accounts given ``permission`` - directly, or through a bundle
    they were given or start with, and not taken away. The superuser is left
    out: they hold everything by the flag. A ceiling is the backend's to
    apply: ``somebody_holds`` asks it.

    ``is_active`` is ``False`` for the accounts switched off instead, and
    ``None`` for both.
    """
    app_label, codename = permission.split('.', 1)
    row = Permission.objects.filter(content_type__app_label=app_label, codename=codename)
    groups = Group.objects.filter(permissions__in=row)
    revoked = PermissionRevocation.objects.filter(permission__in=row).values('user')
    people = get_user_model().objects.filter(is_superuser=False)
    people = people if is_active is None else people.filter(is_active=is_active)
    group_field = groups_lookup().removeprefix('group__')

    starting = limits().people_starting_with(groups).values('pk')
    through_bundles = Q(pk__in=groups.values(group_field)) | Q(pk__in=starting)

    return people.filter(
        Q(user_permissions__in=row) | (through_bundles & ~Q(pk__in=revoked))
    ).distinct()
