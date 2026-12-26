"""
Unit tests for duplicate prevention, boot volume safety checks, and instance launching.
"""

import unittest
from unittest.mock import MagicMock, patch

import oci

from src.config import Config
from src.instance_manager import (
    SafetyCheckError,
    check_existing_instance,
    launch_instance_from_boot_volume,
    launch_instance_from_image,
    resolve_availability_domain,
    resolve_availability_domains,
    resolve_latest_image,
    verify_boot_volume_safety,
    verify_subnet_safety,
)


class TestInstanceManager(unittest.TestCase):
    """Test suite for instance management logic and safety checks."""

    def setUp(self):
        self.config = Config(
            tenancy="ocid1.tenancy.oc1..123",
            user="ocid1.user.oc1..123",
            fingerprint="aa:bb:cc:dd",
            region="ap-mumbai-1",
            key_content="dummy_key",
            compartment_id="ocid1.compartment.oc1..123",
            availability_domain="AD-1",
            subnet_id="ocid1.subnet.oc1.ap-mumbai-1..123",
            boot_volume_id="ocid1.bootvolume.oc1.ap-mumbai-1..123",
            instance_name="kron_new",
            shape="VM.Standard.A1.Flex",
            ocpus=2.0,
            memory_in_gbs=12.0,
            assign_public_ip=True,
        )

    def test_resolve_availability_domain_fuzzy_match(self):
        """Matches short name 'AD-1' against full tenancy AD string."""
        mock_identity = MagicMock()
        mock_ad = MagicMock()
        mock_ad.name = "kONR:AP-MUMBAI-1-AD-1"
        mock_identity.list_availability_domains.return_value.data = [mock_ad]

        resolved = resolve_availability_domain(
            mock_identity,
            compartment_id="ocid1.compartment.oc1..123",
            target_ad="AD-1",
        )
        self.assertEqual(resolved, "kONR:AP-MUMBAI-1-AD-1")

    def test_check_existing_instance_found(self):
        """Detects existing active instance and prevents duplicate launch."""
        mock_compute = MagicMock()
        inst1 = MagicMock()
        inst1.id = "ocid1.instance.oc1..already_running_vm"
        inst1.display_name = "kron_new"
        inst1.lifecycle_state = "RUNNING"
        inst1.shape = "VM.Standard.A1.Flex"
        inst1.availability_domain = "kONR:AP-MUMBAI-1-AD-1"
        inst1.compartment_id = "ocid1.compartment.oc1..123"

        mock_compute.list_instances.return_value.data = [inst1]

        res = check_existing_instance(mock_compute, "ocid1.compartment.oc1..123", "kron_new")
        self.assertIsNotNone(res)
        self.assertEqual(res.id, "ocid1.instance.oc1..already_running_vm")
        self.assertEqual(res.lifecycle_state, "RUNNING")

    def test_check_existing_instance_ignores_terminated(self):
        """Ignores TERMINATED instances and allows launch to proceed."""
        mock_compute = MagicMock()
        inst_term = MagicMock()
        inst_term.id = "ocid1.instance.oc1..old_dead_vm"
        inst_term.display_name = "kron_new"
        inst_term.lifecycle_state = "TERMINATED"

        mock_compute.list_instances.return_value.data = [inst_term]

        res = check_existing_instance(mock_compute, "ocid1.compartment.oc1..123", "kron_new")
        self.assertIsNone(res)

    def test_boot_volume_safety_fails_if_state_not_available(self):
        """Rejects boot volume if state is PROVISIONING or FAULTY."""
        mock_bs = MagicMock()
        mock_comp = MagicMock()

        bv = MagicMock()
        bv.lifecycle_state = "PROVISIONING"
        bv.availability_domain = "kONR:AP-MUMBAI-1-AD-1"
        bv.display_name = "kron-ai"
        mock_bs.get_boot_volume.return_value.data = bv

        with self.assertRaises(SafetyCheckError) as ctx:
            verify_boot_volume_safety(
                mock_bs, mock_comp, "comp_123", "bv_123", "kONR:AP-MUMBAI-1-AD-1"
            )
        self.assertIn("must be 'AVAILABLE'", str(ctx.exception))

    def test_boot_volume_safety_fails_if_ad_mismatch(self):
        """Rejects boot volume if its AD differs from target AD."""
        mock_bs = MagicMock()
        mock_comp = MagicMock()

        bv = MagicMock()
        bv.lifecycle_state = "AVAILABLE"
        bv.availability_domain = "kONR:AP-MUMBAI-1-AD-2"  # Different AD
        bv.display_name = "kron-ai"
        mock_bs.get_boot_volume.return_value.data = bv

        with self.assertRaises(SafetyCheckError) as ctx:
            verify_boot_volume_safety(
                mock_bs, mock_comp, "comp_123", "bv_123", "kONR:AP-MUMBAI-1-AD-1"
            )
        self.assertIn("Availability Domain mismatch", str(ctx.exception))

    def test_boot_volume_safety_fails_if_attached(self):
        """Rejects launch if boot volume is currently attached to an active instance."""
        mock_bs = MagicMock()
        mock_comp = MagicMock()

        bv = MagicMock()
        bv.lifecycle_state = "AVAILABLE"
        bv.availability_domain = "kONR:AP-MUMBAI-1-AD-1"
        bv.display_name = "kron-ai"
        mock_bs.get_boot_volume.return_value.data = bv

        attachment = MagicMock()
        attachment.lifecycle_state = "ATTACHED"
        attachment.instance_id = "ocid1.instance.oc1..some_other_instance"
        mock_comp.list_boot_volume_attachments.return_value.data = [attachment]

        with self.assertRaises(SafetyCheckError) as ctx:
            verify_boot_volume_safety(
                mock_bs, mock_comp, "comp_123", "bv_123", "kONR:AP-MUMBAI-1-AD-1"
            )
        self.assertIn("currently attached to instance", str(ctx.exception))
        self.assertIn("NEVER detaches volumes automatically", str(ctx.exception))

    def test_boot_volume_safety_passes_when_detached_and_available(self):
        """Safety check succeeds when boot volume is AVAILABLE, detached, and in matching AD."""
        mock_bs = MagicMock()
        mock_comp = MagicMock()

        bv = MagicMock()
        bv.lifecycle_state = "AVAILABLE"
        bv.availability_domain = "kONR:AP-MUMBAI-1-AD-1"
        bv.display_name = "kron-ai"
        mock_bs.get_boot_volume.return_value.data = bv

        # No active attachments
        mock_comp.list_boot_volume_attachments.return_value.data = []

        # Should not raise exception
        verify_boot_volume_safety(
            mock_bs, mock_comp, "comp_123", "bv_123", "kONR:AP-MUMBAI-1-AD-1"
        )

    def test_subnet_safety_checks(self):
        """Subnet safety checks validate state and regional vs AD match."""
        mock_vn = MagicMock()
        subnet = MagicMock()
        subnet.lifecycle_state = "AVAILABLE"
        subnet.availability_domain = None  # Regional subnet
        subnet.display_name = "public-subnet-v1_kron"
        mock_vn.get_subnet.return_value.data = subnet

        # Regional subnet should succeed
        verify_subnet_safety(mock_vn, "subnet_123", "kONR:AP-MUMBAI-1-AD-1")

        # AD-mismatched subnet should raise SafetyCheckError
        subnet.availability_domain = "kONR:AP-MUMBAI-1-AD-2"
        with self.assertRaises(SafetyCheckError):
            verify_subnet_safety(mock_vn, "subnet_123", "kONR:AP-MUMBAI-1-AD-1")

    def test_launch_instance_uses_boot_volume_source(self):
        """Verifies that launch uses InstanceSourceViaBootVolumeDetails with correct parameters."""
        mock_compute = MagicMock()
        created_inst = MagicMock()
        created_inst.id = "ocid1.instance.oc1.ap-mumbai-1..newly_launched_vm"
        created_inst.display_name = "kron_new"
        created_inst.lifecycle_state = "PROVISIONING"
        created_inst.shape = "VM.Standard.A1.Flex"
        created_inst.availability_domain = "kONR:AP-MUMBAI-1-AD-1"
        created_inst.compartment_id = self.config.compartment_id
        mock_compute.launch_instance.return_value.data = created_inst

        result = launch_instance_from_boot_volume(
            mock_compute, self.config, "kONR:AP-MUMBAI-1-AD-1"
        )

        self.assertEqual(result.id, "ocid1.instance.oc1.ap-mumbai-1..newly_launched_vm")
        self.assertEqual(result.display_name, "kron_new")

        # Verify launch call arguments
        mock_compute.launch_instance.assert_called_once()
        call_arg = mock_compute.launch_instance.call_args[0][0]

        # Verify source details is InstanceSourceViaBootVolumeDetails
        self.assertIsInstance(
            call_arg.source_details,
            oci.core.models.InstanceSourceViaBootVolumeDetails,
        )
        self.assertEqual(call_arg.source_details.source_type, "bootVolume")
        self.assertEqual(call_arg.source_details.boot_volume_id, self.config.boot_volume_id)

        # Verify shape config
        self.assertEqual(call_arg.shape, "VM.Standard.A1.Flex")
        self.assertEqual(call_arg.shape_config.ocpus, 2.0)
        self.assertEqual(call_arg.shape_config.memory_in_gbs, 12.0)

        # Verify VNIC
        self.assertTrue(call_arg.create_vnic_details.assign_public_ip)
        self.assertEqual(call_arg.create_vnic_details.subnet_id, self.config.subnet_id)

    def test_resolve_availability_domains_all_and_csv(self):
        """Resolves 'ALL' and comma-separated AD lists in order."""
        mock_identity = MagicMock()
        ads = []
        for idx in (1, 2, 3):
            ad = MagicMock()
            ad.name = f"xrPP:EU-FRANKFURT-1-AD-{idx}"
            ads.append(ad)
        mock_identity.list_availability_domains.return_value.data = ads

        all_ads = resolve_availability_domains(mock_identity, "comp_123", "ALL")
        self.assertEqual(all_ads, [
            "xrPP:EU-FRANKFURT-1-AD-1",
            "xrPP:EU-FRANKFURT-1-AD-2",
            "xrPP:EU-FRANKFURT-1-AD-3",
        ])

        csv_ads = resolve_availability_domains(mock_identity, "comp_123", "AD-3, AD-1")
        self.assertEqual(csv_ads, [
            "xrPP:EU-FRANKFURT-1-AD-3",
            "xrPP:EU-FRANKFURT-1-AD-1",
        ])

    def test_resolve_latest_image_prefers_minimal_matching_version(self):
        """Prefers Minimal Ubuntu image matching os_version."""
        mock_compute = MagicMock()
        img_std = MagicMock()
        img_std.id = "ocid1.image.oc1..std24"
        img_std.operating_system = "Canonical Ubuntu"
        img_std.operating_system_version = "24.04"
        img_std.display_name = "Canonical-Ubuntu-24.04-aarch64-2026.11.05-0"

        img_min = MagicMock()
        img_min.id = "ocid1.image.oc1..min24"
        img_min.operating_system = "Canonical Ubuntu"
        img_min.operating_system_version = "24.04 Minimal aarch64"
        img_min.display_name = "Canonical-Ubuntu-24.04-Minimal-aarch64-2026.11.05-0"

        mock_compute.list_images.return_value.data = [img_std, img_min]

        chosen_id = resolve_latest_image(
            mock_compute, "comp_123", "VM.Standard.A1.Flex", "Canonical Ubuntu", "24.04"
        )
        self.assertEqual(chosen_id, "ocid1.image.oc1..min24")

    def test_launch_instance_from_image(self):
        """Verifies image launch sets InstanceSourceViaImageDetails and ssh_authorized_keys."""
        mock_compute = MagicMock()
        created_inst = MagicMock()
        created_inst.id = "ocid1.instance.oc1.eu-frankfurt-1..new_vm"
        created_inst.display_name = "kron"
        created_inst.lifecycle_state = "PROVISIONING"
        created_inst.shape = "VM.Standard.A1.Flex"
        created_inst.availability_domain = "xrPP:EU-FRANKFURT-1-AD-3"
        created_inst.compartment_id = self.config.compartment_id
        mock_compute.launch_instance.return_value.data = created_inst

        img_cfg = Config(
            tenancy=self.config.tenancy,
            user=self.config.user,
            fingerprint=self.config.fingerprint,
            region="eu-frankfurt-1",
            key_content="dummy_key",
            compartment_id=self.config.compartment_id,
            availability_domain="ALL",
            subnet_id=self.config.subnet_id,
            ssh_public_key="ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQ test@pc",
            boot_volume_size_in_gbs=50,
            instance_name="kron",
            ocpus=1.0,
            memory_in_gbs=6.0,
        )

        result = launch_instance_from_image(
            mock_compute, img_cfg, "xrPP:EU-FRANKFURT-1-AD-3", "ocid1.image.oc1..min24"
        )
        self.assertEqual(result.id, "ocid1.instance.oc1.eu-frankfurt-1..new_vm")
        call_arg = mock_compute.launch_instance.call_args[0][0]
        self.assertIsInstance(
            call_arg.source_details,
            oci.core.models.InstanceSourceViaImageDetails,
        )
        self.assertEqual(call_arg.source_details.image_id, "ocid1.image.oc1..min24")
        self.assertEqual(call_arg.source_details.boot_volume_size_in_gbs, 50)
        self.assertEqual(
            call_arg.metadata["ssh_authorized_keys"],
            "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQ test@pc",
        )


if __name__ == "__main__":
    unittest.main()
