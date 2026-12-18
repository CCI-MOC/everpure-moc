# Pure FlashBlade Setup

This document describes the Pure FlashBlade configuration steps required for Everpure FlashBlade storage in MOC clusters in a secure multi-tenant fashion, as described in this document: https://support.everpuredata.com/r/nvidia/multitenancy-network-setup

Note: A max of 200 realms are supported per flashblade.

## Quickstart

At a high level, we want to create a realm with a dedicated server that has an interface on a dedicated, isolated VLAN.

## Create a Realm for Your Cluster

From the Pure dashboard, click Storage and navigate to the Realms tab. Create a new realm. Avoid reusing realms for production clusters, because the credentials are scoped to a realm.

## Creating a Management Access Policy and a User

Under Policies > Management Access, create a policy scoped to your realm and assign it the "storage" role.

Next, go to Settings > Users. Create a serviceaccount with the access policy set to the one created in the previous step.
Then generate token for this service account. We will use this token with the CSI driver.

## Create a Server

Within the same realm, create a server. This server is used to provide NFS and object storage from that realm. When you create the server, it will prompt you to create an interface; this is where you select the subnet on the dedicated VLAN for the cluster and assign an IP. The name of the server and the NFS endpoint will be used by the CSI driver.

When creating the server it'll prompt you to Choose a DNS configuration. Choose "Create new DNS configuration". Ask your network admin what settings to choose here. For our flashblade installation set:

DNS Configuration Scope: <your realm>
Domain: massopen.cloud
Nameservers: The gateway of the network since we server DNS on it.
Source: Resuse new. It will use the newly created interface.

## Create a Filesystem in Your Realm

Because we will be using the CSI driver, we do not need to manually create any filesystems. For testing, however, we can create one.

## Create an NFS Export Policy

If an NFS export policy does not exist, the CSI driver will create one automatically, but it may not specify all the features we need.

With an NFS export policy, we can specify transport security options such as TLS or Kerberos privacy (krb5p). We can also restrict which clients can mount NFS volumes by specifying a network CIDR.

We should stick to root-squash unless there is a specific need.

There is a bug in the CSI driver where a user-created NFS export policy is deleted by the CSI driver. To work around it, create a small dummy filesystem manually and export it using your NFS export policy. https://github.com/CCI-MOC/ops-issues/issues/1752

## Create a Filesystem Export

From the menu in our realm, we can create a filesystem export by choosing the filesystem and selecting the policy to use for the export. For dynamically provisioned volumes created by the CSI driver, there is nothing to do.

## TLS Configuration

To have FlashBlade serve an SSL certificate on an interface that is part of a realm, follow these steps.

1. Go to Settings > Certificates > Array Certificates.
   - From here, either generate a self-signed certificate or import one.
   - The certificate's Subject Alternative Names should include the IP address of your NFS interface.
   - FlashBlade does not show a realm to choose when creating this certificate. To scope it to a realm, name the certificate as `realm-name::certificate-name`. The `::` does the trick.

2. Go to Policies > Network Security > TLS > TLS Policies.
   - Create a new TLS policy. This menu will show the option to scope it to your realm. Then choose the certificate created in step 1.

3. After you create the policy, click on it. On the right, you will see the Members section. Add the interface of your server here. This associates the certificate with the interface.

The `flashblade_realm` Ansible role does all three steps. Instead of having the FlashBlade generate the certificate, it makes a self-signed certificate with openssl that is marked as a CA, and imports it. HAProxy in object-storage-proxy only accepts a CA certificate as `backend.cacert`, which the FlashBlade's own certificates are not. This needs OpenSSL 3 as `openssl` on `PATH`, not macOS's LibreSSL (`brew install openssl@3`). The certificate is valid for 5 years (`fb_cert_days`), and its name constraints limit it to the names in it.

The certificate always names the realm's `interface_address`, since clients reach the realm by that IP. If the realm is also reached by DNS names, list them in `cert_subject_alternative_names` on the realm:

```yaml
realms:
  - name: jetty
    interface_address: 10.9.6.10
    cert_subject_alternative_names:
      - jetty-nfs.massopen.cloud
```

When it makes a certificate, the role also writes it (not the key) to AWS Secrets Manager: `cluster/<realm>/nfs-tls-ca`, which the nfs-tls chart reads for `tlshd`, and `cluster/<realm>/s3-tls-ca` for the VIP that serves S3. object-storage-proxy does not read `s3-tls-ca`; its `backend.cacert` is set by hand from it.

The role generates a certificate only when the realm does not already have one, so re-running the playbook over existing realms leaves their certificates alone. This means editing a realm's `interface_address` or `cert_subject_alternative_names` does *not* update a certificate that already exists. It also leaves an existing TLS policy pointing at whatever certificate it uses, even one put there by hand.

Rotating a certificate makes a new key, so new TLS handshakes from the cluster fail until it trusts the new certificate. To rotate, name the realms with `only_realms` and force a new certificate. The playbook refuses to force a rotation without `only_realms`, so all realms can't be rotated by accident:

```console
$ ansible-playbook -i inventory.yaml flashblade-realm.yaml -e only_realms=jetty -e fb_force_cert_regenerate=true
```

`only_realms` takes a comma-separated list, and also works without the force flags to run the playbook over just those realms.

Realms made before the role made CA certificates still serve a FlashBlade-generated one; rotate them the same way to give them a CA certificate. A TLS policy that was pointed at another certificate by hand keeps serving that one after a rotation. Point it back at `<realm>::realm-cert` (or `<realm>::s3-cert`) by hand.

## Dedicated S3 network (optional)

By default a realm has one server and one interface on the realm's subnet, serving both NFS and S3. The NFS export policy allows that whole subnet with `no-squash`. So anything with an address on it, including the object-storage-proxy pods, can mount every file system in the realm as root with a user-space NFS client. No privileges are needed.

To keep S3 clients away from NFS, add an `s3_network` block to the realm. This gives the realm a second server, `<realm>::s3-server`, with its own interface on a separate subnet and VLAN, and exports the object store account through that server. The S3 server has no file system exports, and the NFS export rules don't allow the S3 subnet, so clients on the S3 network can't use NFS.

```yaml
realms:
  - name: jetty
    interface_address: 10.9.6.10
    subnet_prefix: 10.9.6.0/24
    subnet_vlan: 2316
    subnet_gateway: 10.9.6.1
    # ...
    s3_network:
      interface_address: 10.9.106.10
      subnet_prefix: 10.9.106.0/24
      subnet_vlan: 2416
      subnet_gateway: 10.9.106.1
```

All four fields are required. `ansible/tests/test_realms.py` checks that the S3 subnet, VLAN and interface address don't clash with the realm's NFS network or any other realm's.

The role creates the `<realm>-s3-subnet` subnet, the S3 server (using the realm DNS), the `<realm>::s3-interface` VIP, and a separate certificate and TLS policy (`<realm>::s3-cert` and `<realm>::s3-tls-policy`). The NFS certificate is not touched. To rotate the S3 certificate, run with `-e only_realms=<realm> -e fb_force_s3_cert_regenerate=true`.

On the cluster, the object-storage-proxy attaches to the S3 VLAN instead of the NFS VLAN, and uses the S3 interface address as its backend. The nodes need the S3 VLAN on a bridge, but no address on it.

### Adding an S3 network to an existing realm

An existing realm's S3 account is already exported via the NFS server. The role leaves that export in place until you remove it with `fb_s3_keep_nfs_export=false`, so S3 keeps working while clients move:

1. Add the `s3_network` block, and set up the S3 VLAN on the switches and the nodes' bridge.
2. Run the playbook. This creates the S3 server alongside the NFS server.
3. Move the object-storage-proxy to the S3 network and interface address, and check that S3 works.
4. Remove the export via the NFS server:

   ```console
   $ ansible-playbook -i inventory.yaml flashblade-realm.yaml -e fb_s3_keep_nfs_export=false
   ```

Until step 4, S3 is still reachable from the NFS network.

## Removing a realm

`flashblade-realm.yaml` only creates realms. Removing a realm from `realms.yaml` leaves it on the FlashBlade, so remove it with `flashblade-realm-remove.yaml`, naming the realms explicitly:

```console
$ ansible-playbook -i inventory.yaml flashblade-realm-remove.yaml -e remove_realms=jetty
```

A realm cannot be destroyed while anything is left in it, so the playbook removes everything `flashblade_realm` created: the service account and its management policy, the S3 users, keys, exports and account, the realm's TLS policies, certificates and NFS export policies, its servers, interfaces and DNS, then the realm itself, its subnets (`<realm>-subnet`, and `<realm>-s3-subnet` if it has a dedicated S3 network), and the realm's `cluster/<realm>/portworx`, `pure-cosi`, `nfs-tls-ca` and `s3-tls-ca` secrets in AWS Secrets Manager. Before it removes anything it asks you to type the realm name.

It refuses to run on a realm that is still in `realms.yaml`, and it stops if the realm still holds file systems, snapshots or buckets, including destroyed ones waiting to be eradicated. Most realms hold at least the dummy file system from the export policy workaround above. To destroy and **eradicate** that data as well, add `-e delete_data=true`.

To run without a terminal, confirm up front with `-e confirm_realms=<the same realm names>` instead of typing at the prompt. To leave the AWS secrets alone, for example when running without AWS credentials, add `-e delete_aws_secrets=false`.

To rename a realm, which realms named after their clusters need when a cluster is replaced, take the old entry out of `realms.yaml` and add the new one, remove the old realm with this playbook, then run `flashblade-realm.yaml`. The old realm has to go first, since the new one reuses its VLAN, subnet and interface address.
