"""
Somebody's access is never written through their account - at any door.

The admin site kept a person's bundles, their permissions, the superuser's
flag and their role out of the user page. The API and a form did not:
whoever could change accounts made themselves a superuser, or gave
themselves any bundle they could see, round every safety rule. If these
fail, a door writes somebody's access as if it were their name.
"""

from typing import Any

import pytest
from django import forms
from django.contrib.auth.models import Group
from django.test import override_settings
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate

from clearance.drf.viewsets import ScopedModelViewSet
from clearance.forms import ProtectedFieldsFormMixin
from clearance.roles.models import Role, RoleBundle
from tests.conftest import MakeBundle, MakeUser, permission
from tests.project.accounts.models import Person

pytestmark = pytest.mark.django_db

PEOPLE = (('accounts.view_person', 'all'), ('accounts.change_person', 'all'))
BUNDLES = (('auth.view_group', 'all'), ('auth.view_permission', 'all'))
ATTRIBUTE = {
    'ROLE_RESOLVER': 'clearance.roles.resolvers.AttributeResolver',
    'ROLE_ATTRIBUTE': 'region',
}


class PersonSerializer(serializers.ModelSerializer):  # type: ignore[type-arg]
    """Written knowing nothing of the library, as a project's people API is."""

    class Meta:
        model = Person
        fields = ('id', 'username', 'region', 'is_superuser', 'groups', 'user_permissions')


class PersonViewSet(ScopedModelViewSet):
    queryset = Person.objects.all()
    serializer_class = PersonSerializer


def send(actor: Person, method: str, person: Person | None, data: Any, **kwargs: Any) -> Response:
    """``method`` sent by ``actor`` to the people API - for ``person``, or to make one."""
    url = '/people/' if person is None else f'/people/{person.pk}/'
    request = getattr(APIRequestFactory(), method)(url, data, **{'format': 'json', **kwargs})
    force_authenticate(request, user=actor)
    actions = {'get': 'retrieve', 'patch': 'partial_update', 'put': 'update', 'post': 'create'}
    view = PersonViewSet.as_view({method: actions[method]})
    response: Response = view(request) if person is None else view(request, pk=person.pk)
    return response


def fresh(person: Person) -> Person:
    return Person.objects.get(pk=person.pk)


# ---------------------------------------------------------------------- the API


def test_nobody_makes_themselves_or_anybody_else_a_superuser_through_the_api(
    make_user: MakeUser,
) -> None:
    clerk = make_user(*PEOPLE)

    for person in (clerk, make_user()):
        response = send(clerk, 'patch', person, {'is_superuser': True})

        assert response.status_code == 400
        assert list(response.data) == ['is_superuser']
        assert not fresh(person).is_superuser


def test_nobody_gives_a_bundle_or_a_permission_through_the_api(
    make_user: MakeUser, make_bundle: MakeBundle
) -> None:
    """Even one they may see - and even the superuser: bundles are given under the rules."""
    everything = make_bundle({'clearance.permission_edit': None, 'lending.loan_view': 'all'})
    loan_view = permission('lending.loan_view')
    clerk = make_user(*PEOPLE, *BUNDLES)
    owner = make_user(superuser=True)

    for actor, person in ((clerk, clerk), (clerk, make_user()), (owner, make_user())):
        given = send(actor, 'patch', person, {'groups': [everything.pk]})
        granted = send(actor, 'patch', person, {'user_permissions': [loan_view.pk]})

        assert (given.status_code, list(given.data)) == (400, ['groups'])
        assert (granted.status_code, list(granted.data)) == (400, ['user_permissions'])
        assert not fresh(person).groups.exists()
        assert loan_view not in fresh(person).user_permissions.all()

    assert not fresh(clerk).has_perm('lending.loan_view')


@override_settings(CLEARANCE=ATTRIBUTE)
def test_nobody_gives_themselves_a_role_through_the_api(
    make_user: MakeUser, make_bundle: MakeBundle
) -> None:
    role = Role.objects.create(code='north', name='Managers of the north', limited=False)
    RoleBundle.objects.create(role=role, group=make_bundle({'lending.loan_approve': 'all'}))
    clerk = make_user(*PEOPLE)

    response = send(clerk, 'patch', clerk, {'region': 'north'})

    assert (response.status_code, list(response.data)) == (400, ['region'])
    assert not fresh(clerk).has_perm('lending.loan_approve')


@override_settings(CLEARANCE=ATTRIBUTE)
def test_the_superuser_makes_a_superuser_and_gives_a_role_through_the_api(
    make_user: MakeUser,
) -> None:
    Role.objects.create(code='north', name='Managers of the north', limited=False)
    owner, person = make_user(superuser=True), make_user()

    response = send(owner, 'patch', person, {'is_superuser': True, 'region': 'north'})

    assert response.status_code == 200
    assert (fresh(person).is_superuser, fresh(person).region) == (True, 'north')


def test_what_an_account_holds_sent_back_unchanged_is_no_change(
    make_user: MakeUser, make_bundle: MakeBundle
) -> None:
    """A client sends back what it read: the bundles the account holds are no change."""
    clerk = make_user(*PEOPLE, *BUNDLES)
    bundle = make_bundle({'accounts.view_person': 'all'})
    person = make_user(bundles=(bundle,))
    read = send(clerk, 'get', person, None).data

    assert send(clerk, 'put', person, read).status_code == 200
    # Sent as a form, one bundle is one value; sent as nothing, it is none.
    form = send(clerk, 'patch', person, {'groups': str(bundle.pk)}, format='multipart')
    assert form.status_code == 200
    assert send(clerk, 'patch', make_user(), {'groups': None}).status_code == 200
    assert list(fresh(person).groups.all()) == [bundle]


def test_an_account_made_through_the_api_is_made_holding_nothing(
    make_user: MakeUser, make_bundle: MakeBundle
) -> None:
    maker = make_user(*PEOPLE, *BUNDLES, ('accounts.add_person', 'all'))
    everything = make_bundle({'clearance.permission_edit': None})

    as_superuser = send(maker, 'post', None, {'username': 'one', 'is_superuser': True})
    with_bundle = send(maker, 'post', None, {'username': 'two', 'groups': [everything.pk]})
    plain = send(maker, 'post', None, {'username': 'three', 'is_superuser': False})

    assert (as_superuser.status_code, list(as_superuser.data)) == (400, ['is_superuser'])
    assert (with_bundle.status_code, list(with_bundle.data)) == (400, ['groups'])
    assert plain.status_code == 201
    assert list(Person.objects.filter(username__in=('one', 'two', 'three'))) == [
        Person.objects.get(username='three')
    ]


# ---------------------------------------------------------------------- a form


class PersonForm(ProtectedFieldsFormMixin, forms.ModelForm):  # type: ignore[type-arg]
    class Meta:
        model = Person
        fields = ('username', 'is_superuser', 'groups')


def test_a_form_shows_somebodys_access_and_never_writes_it(
    make_user: MakeUser, make_bundle: MakeBundle
) -> None:
    everything = make_bundle({'clearance.permission_edit': None})
    clerk = make_user(*PEOPLE)
    sent = {'username': clerk.username, 'is_superuser': 'on', 'groups': [everything.pk]}
    form = PersonForm(sent, instance=clerk, user=clerk)

    assert form.fields['is_superuser'].disabled
    assert form.fields['groups'].disabled
    assert form.is_valid()
    form.save()
    assert not fresh(clerk).is_superuser
    assert not Group.objects.filter(user=clerk).exists()


def test_the_superusers_form_writes_the_flag_but_not_the_bundles(make_user: MakeUser) -> None:
    form = PersonForm(instance=make_user(), user=make_user(superuser=True))

    assert not form.fields['is_superuser'].disabled
    assert form.fields['groups'].disabled
