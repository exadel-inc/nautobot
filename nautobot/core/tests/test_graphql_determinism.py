"""Regression tests for deterministic, complete results of Golden Config `sot_agg`-style GraphQL queries."""

import json
import uuid

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import override_settings
from django.test.client import RequestFactory
from django.urls import reverse
from rest_framework import status

from nautobot.core.graphql import execute_query
from nautobot.core.testing import TestCase
from nautobot.core.testing.api import APITestCase
from nautobot.dcim.choices import InterfaceModeChoices, InterfaceTypeChoices
from nautobot.dcim.models import Device, DeviceType, Interface, Location, Manufacturer
from nautobot.extras.models import Role, Status
from nautobot.ipam.models import IPAddress, IPAddressToInterface, Namespace, Prefix, VLAN
from nautobot.users.models import ObjectPermission

User = get_user_model()

DEVICE_COUNT = 2
INTERFACES_PER_DEVICE = 20
TAGGED_INTERFACES_PER_DEVICE = 3
TAGGED_VLANS_PER_INTERFACE = 2
REPEATS = 10

SOT_AGG_QUERY = """
query ($device_id: ID!) {
  device(id: $device_id) {
    name
    interfaces {
      name
      mode
      role { name }
      untagged_vlan { vid }
      tagged_vlans { vid }
      ip_addresses { address }
    }
    access_interfaces: interfaces(mode: "access") {
      name
      mode
      role { name }
      untagged_vlan { vid }
      tagged_vlans { vid }
      ip_addresses { address }
    }
  }
}
"""


def _create_ip_assignment_data(test_case_cls):
    """Create devices with access interfaces and a few tagged interfaces.

    Every interface has its own untagged VLAN and IP address; tagged interfaces also carry tagged VLANs.
    """
    manufacturer = Manufacturer.objects.first()
    device_type = DeviceType.objects.create(manufacturer=manufacturer, model="determinism test device type")
    device_role = Role.objects.get_for_model(Device).first()
    device_status = Status.objects.get_for_model(Device).first()
    interface_status = Status.objects.get_for_model(Interface).first()
    interface_role = Role.objects.get_for_model(Interface).first()
    ip_status = Status.objects.get_for_model(IPAddress).first()
    prefix_status = Status.objects.get_for_model(Prefix).first()
    vlan_status = Status.objects.get_for_model(VLAN).first()
    location = Location.objects.filter(location_type__name="Campus").first()
    namespace = Namespace.objects.create(name="determinism test namespace")
    Prefix.objects.create(prefix="10.0.0.0/8", namespace=namespace, status=prefix_status)

    test_case_cls.devices = []
    test_case_cls.interfaces = []
    test_case_cls.tagged_interfaces = {}
    for d in range(DEVICE_COUNT):
        device = Device.objects.create(
            name=f"determinism-device-{d}",
            device_type=device_type,
            role=device_role,
            location=location,
            status=device_status,
        )
        test_case_cls.devices.append(device)
        for i in range(INTERFACES_PER_DEVICE):
            vid = 100 + d * 100 + i
            untagged = VLAN.objects.create(vid=vid, name=f"determinism-vlan-{vid}", status=vlan_status)
            interface = Interface.objects.create(
                device=device,
                name=f"determinism-{i:02d}",
                type=InterfaceTypeChoices.TYPE_1GE_FIXED,
                status=interface_status,
                role=interface_role if i % 2 else None,
                mode=InterfaceModeChoices.MODE_ACCESS,
                untagged_vlan=untagged,
            )
            ip = IPAddress.objects.create(address=f"10.{d}.{i}.1/24", namespace=namespace, status=ip_status)
            interface.add_ip_addresses(ip)
            test_case_cls.interfaces.append(interface)
        for t in range(TAGGED_INTERFACES_PER_DEVICE):
            vid = 1000 + d * 100 + t * 10
            untagged = VLAN.objects.create(vid=vid, name=f"determinism-vlan-{vid}", status=vlan_status)
            interface = Interface.objects.create(
                device=device,
                name=f"determinism-tagged-{t}",
                type=InterfaceTypeChoices.TYPE_1GE_FIXED,
                status=interface_status,
                mode=InterfaceModeChoices.MODE_TAGGED,
                untagged_vlan=untagged,
            )
            tagged = [
                VLAN.objects.create(vid=vid + n + 1, name=f"determinism-vlan-{vid + n + 1}", status=vlan_status)
                for n in range(TAGGED_VLANS_PER_INTERFACE)
            ]
            interface.tagged_vlans.set(tagged)
            ip = IPAddress.objects.create(address=f"10.{d}.{100 + t}.1/24", namespace=namespace, status=ip_status)
            interface.add_ip_addresses(ip)
            test_case_cls.interfaces.append(interface)
            test_case_cls.tagged_interfaces[(d, interface.name)] = sorted(v.vid for v in tagged)


class SotAggGraphQLDeterminismTest(TestCase):
    """A `sot_agg`-style query must return complete, identical results on every execution."""

    devices = ()
    interfaces = ()
    tagged_interfaces = {}

    @classmethod
    def setUpTestData(cls):
        _create_ip_assignment_data(cls)
        cls.superuser = User.objects.create(username="determinism_superuser", is_active=True, is_superuser=True)
        cls.unconstrained_user = User.objects.create(username="determinism_unconstrained", is_active=True)
        permission = ObjectPermission.objects.create(name="determinism view all", actions=["view"])
        permission.object_types.set(
            ContentType.objects.get_for_models(
                Device, Interface, VLAN, IPAddress, IPAddressToInterface, Role, Status
            ).values()
        )
        permission.users.add(cls.unconstrained_user)

    def _run(self, user, request=None):
        results = []
        for device in self.devices:
            result = execute_query(
                SOT_AGG_QUERY, variables={"device_id": str(device.pk)}, request=request, user=None if request else user
            )
            self.assertIsNone(result.errors, msg=str(result.errors))
            results.append(result.data)
        return results

    def _assert_complete(self, data):
        for d, device_data in enumerate(data):
            access = device_data["device"]["access_interfaces"]
            self.assertEqual(len(access), INTERFACES_PER_DEVICE)
            for interface in access:
                self.assertEqual(interface["mode"], "ACCESS")
                self.assertIsNotNone(interface["untagged_vlan"], msg=interface["name"])
                self.assertEqual(len(interface["ip_addresses"]), 1, msg=interface["name"])
                self.assertEqual(interface["tagged_vlans"], [], msg=interface["name"])

            created = [i for i in device_data["device"]["interfaces"] if i["name"].startswith("determinism-")]
            self.assertEqual(len(created), INTERFACES_PER_DEVICE + TAGGED_INTERFACES_PER_DEVICE)
            for interface in created:
                self.assertIsNotNone(interface["untagged_vlan"], msg=interface["name"])
                self.assertEqual(len(interface["ip_addresses"]), 1, msg=interface["name"])
            tagged = {i["name"]: i for i in created if i["mode"] == "TAGGED"}
            self.assertEqual(len(tagged), TAGGED_INTERFACES_PER_DEVICE)
            for name, interface in tagged.items():
                self.assertEqual(
                    sorted(v["vid"] for v in interface["tagged_vlans"]),
                    self.tagged_interfaces[(d, name)],
                    msg=name,
                )

    def _assert_deterministic(self, user, reuse_request):
        baseline = None
        for _ in range(REPEATS):
            request = None
            if reuse_request:
                request = RequestFactory().post("/graphql/")
                request.id = uuid.uuid4()
                request.user = user
            data = self._run(user, request=request)
            self._assert_complete(data)
            dumped = json.dumps(data, sort_keys=True)
            if baseline is None:
                baseline = dumped
            self.assertEqual(baseline, dumped)

    def test_superuser_fresh_request(self):
        self._assert_deterministic(self.superuser, reuse_request=False)

    def test_superuser_reused_request(self):
        self._assert_deterministic(self.superuser, reuse_request=True)

    def test_unconstrained_user_fresh_request(self):
        self._assert_deterministic(self.unconstrained_user, reuse_request=False)

    def test_unconstrained_user_reused_request(self):
        self._assert_deterministic(self.unconstrained_user, reuse_request=True)


class IPAddressToInterfaceOrderingTest(APITestCase):
    """`IPAddressToInterface` pages must cover every assignment exactly once.

    The paging tests check page coverage (no gaps or duplicates). On a small table Postgres tends to return a
    stable order even without ORDER BY, so they would likely pass without `Meta.ordering`; `test_default_ordering`
    is what guards the ordering itself, and the GraphQL test also ties the page sequence to that ordering.
    """

    devices = ()
    interfaces = ()
    tagged_interfaces = {}

    @classmethod
    def setUpTestData(cls):
        _create_ip_assignment_data(cls)

    def test_default_ordering(self):
        self.assertEqual(IPAddressToInterface._meta.ordering, ["ip_address_id", "interface_id", "vm_interface_id"])

    @override_settings(EXEMPT_VIEW_PERMISSIONS=["*"])
    def test_graphql_paging_covers_every_assignment_once(self):
        expected = set(IPAddressToInterface.objects.values_list("pk", flat=True).iterator())
        seen = []
        page_size = 7
        for offset in range(0, len(expected) + page_size, page_size):
            result = execute_query(
                "query ($limit: Int, $offset: Int) { ip_address_assignments(limit: $limit, offset: $offset) { id } }",
                variables={"limit": page_size, "offset": offset},
                user=self.user,
            )
            self.assertIsNone(result.errors, msg=str(result.errors))
            seen.extend(uuid.UUID(row["id"]) for row in result.data["ip_address_assignments"])
        self.assertEqual(len(seen), len(expected))
        self.assertEqual(set(seen), expected)
        ordered = list(
            IPAddressToInterface.objects.order_by("ip_address_id", "interface_id", "vm_interface_id").values_list(
                "pk", flat=True
            )
        )
        self.assertEqual(seen, ordered)

    def test_rest_paging_covers_every_assignment_once(self):
        self.add_permissions("ipam.view_ipaddresstointerface")
        expected = set(IPAddressToInterface.objects.values_list("pk", flat=True).iterator())
        seen = []
        page_size = 7
        url = reverse("ipam-api:ipaddresstointerface-list")
        for offset in range(0, len(expected) + page_size, page_size):
            response = self.client.get(f"{url}?limit={page_size}&offset={offset}", **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            seen.extend(uuid.UUID(row["id"]) for row in response.data["results"])
        self.assertEqual(len(seen), len(expected))
        self.assertEqual(set(seen), expected)
