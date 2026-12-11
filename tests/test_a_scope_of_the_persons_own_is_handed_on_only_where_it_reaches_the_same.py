"""
A scope of the person's own - "their region", "their own loans" - is handed
on only to somebody it reaches no row for that it does not reach for the
giver.

If these fail, a manager of the south holding ``loan_view`` in "their region"
hands it to an account of the north - one they hold the password of, or a
colleague - and reads the north's loans through it: a region they never held.
"""

from collections.abc import Callable
from typing import Any

import pytest
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.test import override_settings

from clearance.models import ScopeRule
from clearance.querysets import visible
from clearance.roles.models import Role
from clearance.roles.services import RoleService
from clearance.safety import AccessRefused
from clearance.services import AccessService
from tests.conftest import MakeBundle, MakeUser
from tests.project.accounts.models import Person
from tests.project.lending.models import Loan

pytestmark = pytest.mark.django_db

MANAGER = ('clearance.permission_create', 'clearance.permission_edit')
ATTRIBUTE = {
    'ROLE_RESOLVER': 'clearance.roles.resolvers.AttributeResolver',
    'ROLE_ATTRIBUTE': 'region',
}


def of(region: str, person: Person) -> Person:
    """``person``, living in ``region`` - read back afresh."""
    Person.objects.filter(pk=person.pk).update(region=region)
    return Person.objects.get(pk=person.pk)


def rule(code: str, value: Any) -> None:
    """A rule scope of loans: those whose region is ``value``."""
    scope = ScopeRule(
        content_type=ContentType.objects.get_for_model(Loan), code=code, name=code, match='all'
    )
    scope.conditions = [{'field': 'region', 'operator': 'is', 'value': value}]
    scope.save()


def refused(act: Callable[[], Any]) -> None:
    with pytest.raises(AccessRefused) as refusal:
        act()
    assert refusal.value.rule == 'scope_reaches_further'


@pytest.fixture
def loans(make_user: MakeUser) -> dict[str, Loan]:
    """A loan in each region, and "their region" as a scope of loans."""
    rule('region', {'person': 'region'})
    return {
        region: Loan.objects.create(applicant=make_user(), amount=1, region=region)
        for region in ('south', 'north')
    }


@pytest.fixture
def manager(make_user: MakeUser, loans: dict[str, Loan]) -> Person:
    """Manages access in the south, reading loans in "their region" only."""
    make_user('clearance.permission_edit')  # somebody else who manages access
    return of('south', make_user(*MANAGER, ('lending.loan_view', 'region')))


@pytest.fixture
def regional(make_bundle: MakeBundle) -> Group:
    return make_bundle({'lending.loan_view': 'region'}, name='Regional')


# ---------------------------------------------------------------- one person


def test_granting_their_region_to_somebody_of_another_is_refused(
    manager: Person, make_user: MakeUser, loans: dict[str, Loan]
) -> None:
    north = of('north', make_user())

    refused(lambda: AccessService(actor=manager).grant(north, 'lending.loan_view', 'region'))
    assert list(visible(Loan.objects.all(), Person.objects.get(pk=north.pk))) == []


def test_granting_their_region_to_somebody_of_the_same_is_allowed(
    manager: Person, make_user: MakeUser, loans: dict[str, Loan]
) -> None:
    south = of('south', make_user())

    AccessService(actor=manager).grant(south, 'lending.loan_view', 'region')

    reached = visible(Loan.objects.all(), Person.objects.get(pk=south.pk))
    assert list(reached) == [loans['south']]


def test_an_account_moved_to_another_region_is_not_handed_it_by_a_bundle(
    manager: Person, make_user: MakeUser, regional: Group
) -> None:
    helper = make_user()  # holds nothing: the manager may change it
    helper = of('north', helper)

    refused(lambda: AccessService(actor=manager).give_bundle(helper, regional))
    assert not helper.groups.exists()


def test_a_bundle_is_not_changed_to_reach_another_region_for_whoever_holds_it(
    manager: Person, make_user: MakeUser, make_bundle: MakeBundle
) -> None:
    bundle = make_bundle({'lending.loan_look_up': None})
    of('north', make_user(bundles=(bundle,)))
    access = AccessService(actor=manager)

    refused(
        lambda: access.change_bundle(
            bundle, grants={'lending.loan_look_up': None, 'lending.loan_view': 'region'}
        )
    )
    assert access.bundle_grants(bundle) == {'lending.loan_look_up': None}


def test_a_bundle_held_in_the_same_region_only_is_changed(
    manager: Person, make_user: MakeUser, make_bundle: MakeBundle
) -> None:
    bundle = make_bundle({'lending.loan_look_up': None})
    of('south', make_user(bundles=(bundle,)))
    grants = {'lending.loan_look_up': None, 'lending.loan_view': 'region'}

    AccessService(actor=manager).change_bundle(bundle, grants=grants)

    assert AccessService(actor=None).bundle_grants(bundle) == grants


def test_restoring_their_region_to_somebody_of_another_is_refused(
    manager: Person, make_user: MakeUser, regional: Group
) -> None:
    north, south = (of(region, make_user(bundles=(regional,))) for region in ('north', 'south'))

    for person in (north, south):
        AccessService(actor=None).revoke(person, 'lending.loan_view')

    refused(lambda: AccessService(actor=manager).restore(north, 'lending.loan_view'))
    AccessService(actor=manager).restore(south, 'lending.loan_view')


# ---------------------------------------------------------------- scopes of other kinds


def test_their_own_loans_are_handed_on_only_to_somebody_with_none_the_giver_does_not_reach(
    make_user: MakeUser,
) -> None:
    make_user('clearance.permission_edit')
    giver = make_user('clearance.permission_edit', ('lending.loan_view', 'own'))
    borrower, newcomer = make_user(), make_user()
    Loan.objects.create(applicant=borrower, amount=1)
    access = AccessService(actor=giver)

    refused(lambda: access.grant(borrower, 'lending.loan_view', 'own'))
    access.grant(newcomer, 'lending.loan_view', 'own')  # no loan of theirs to reach


def test_a_scope_reaching_the_same_rows_for_anybody_is_handed_on_to_anybody(
    make_user: MakeUser, loans: dict[str, Loan]
) -> None:
    rule('north', {'constant': 'north'})
    make_user('clearance.permission_edit')
    giver = of('south', make_user('clearance.permission_edit', ('lending.loan_view', 'north')))
    north = of('north', make_user())

    AccessService(actor=giver).grant(north, 'lending.loan_view', 'north')

    assert list(visible(Loan.objects.all(), Person.objects.get(pk=north.pk))) == [loans['north']]


def test_every_row_lets_their_region_be_handed_to_anybody(
    make_user: MakeUser, loans: dict[str, Loan]
) -> None:
    make_user('clearance.permission_edit')
    giver = of('south', make_user('clearance.permission_edit', ('lending.loan_view', 'all')))
    north = of('north', make_user())

    AccessService(actor=giver).grant(north, 'lending.loan_view', 'region')


# ---------------------------------------------------------------- roles


def test_a_role_held_in_another_region_is_not_given_their_region(
    manager: Person, make_user: MakeUser, regional: Group
) -> None:
    roles = RoleService(actor=None)
    role = roles.create_role('clerk', 'Clerk')
    roles.assign(of('north', make_user()), role)

    refused(lambda: RoleService(actor=manager).give_bundle(role, regional))
    assert not role.bundles.exists()


def test_a_role_starting_with_their_region_is_not_assigned_in_another(
    manager: Person, make_user: MakeUser, regional: Group
) -> None:
    role = RoleService(actor=None).create_role('clerk', 'Clerk', bundles=[regional])
    north, south = of('north', make_user()), of('south', make_user())

    refused(lambda: RoleService(actor=manager).assign(north, role))
    RoleService(actor=manager).assign(south, role)


@override_settings(CLEARANCE=ATTRIBUTE)
def test_a_role_read_from_a_field_is_not_made_with_what_its_holders_would_reach(
    make_user: MakeUser,
) -> None:
    make_user('clearance.permission_edit')
    giver = make_user(*MANAGER, ('lending.loan_view', 'own'))
    holder = of('east', make_user())  # holds the role "east" the moment it exists
    Loan.objects.create(applicant=holder, amount=1)
    own = AccessService(actor=None).create_bundle('Own', {'lending.loan_view': 'own'})

    refused(lambda: RoleService(actor=giver).create_role('east', 'East', bundles=[own]))
    assert not Role.objects.filter(code='east').exists(), 'the role was rolled back'

    RoleService(actor=giver).create_role('west', 'West', bundles=[own])  # nobody holds it yet
