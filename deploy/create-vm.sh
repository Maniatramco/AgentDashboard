#!/bin/bash
# Run in OCI Cloud Shell. Creates (Always Free only): a subnet + security list + route table inside the existing
# ags-aegis-vcn (VCN limit is full), and one VM.Standard.E2.1.Micro Ubuntu 24.04 VM with the default ~47 GB boot disk.
set -euo pipefail
T=$OCI_TENANCY
VCN=$(oci network vcn list -c $T --display-name ags-aegis-vcn --query 'data[0].id' --raw-output)
IGW=$(oci network internet-gateway list -c $T --vcn-id $VCN --query 'data[0].id' --raw-output)
RT=$(oci network route-table list -c $T --vcn-id $VCN --display-name workshop-rt --query 'data[0].id' --raw-output 2>/dev/null || true)
[ -n "$RT" ] || RT=$(oci network route-table create -c $T --vcn-id $VCN --display-name workshop-rt \
  --route-rules "[{\"destination\":\"0.0.0.0/0\",\"destinationType\":\"CIDR_BLOCK\",\"networkEntityId\":\"$IGW\"}]" \
  --wait-for-state AVAILABLE --query data.id --raw-output)
SL=$(oci network security-list list -c $T --vcn-id $VCN --display-name workshop-sl --query 'data[0].id' --raw-output 2>/dev/null || true)
[ -n "$SL" ] || SL=$(oci network security-list create -c $T --vcn-id $VCN --display-name workshop-sl \
  --egress-security-rules '[{"destination":"0.0.0.0/0","protocol":"all"}]' \
  --ingress-security-rules '[{"source":"0.0.0.0/0","protocol":"6","description":"HTTPS","tcpOptions":{"destinationPortRange":{"min":443,"max":443}}},{"source":"0.0.0.0/0","protocol":"6","description":"HTTP to HTTPS redirect","tcpOptions":{"destinationPortRange":{"min":80,"max":80}}},{"source":"0.0.0.0/0","protocol":"6","description":"SSH (key only)","tcpOptions":{"destinationPortRange":{"min":22,"max":22}}},{"source":"0.0.0.0/0","protocol":"1","icmpOptions":{"type":3,"code":4}}]' \
  --wait-for-state AVAILABLE --query data.id --raw-output)
SN=$(oci network subnet list -c $T --vcn-id $VCN --display-name workshop-subnet --query 'data[0].id' --raw-output 2>/dev/null || true)
[ -n "$SN" ] || SN=$(oci network subnet create -c $T --vcn-id $VCN --display-name workshop-subnet --cidr-block 10.42.20.0/24 \
  --route-table-id $RT --security-list-ids "[\"$SL\"]" --dns-label workshop --wait-for-state AVAILABLE --query data.id --raw-output)
AD=$(oci iam availability-domain list --query 'data[0].name' --raw-output)
IMG=$(oci compute image list -c $T --operating-system "Canonical Ubuntu" --operating-system-version "24.04" \
  --shape VM.Standard.E2.1.Micro --sort-by TIMECREATED --sort-order DESC --query 'data[0].id' --raw-output)
[ -f ~/.ssh/workshop ] || ssh-keygen -t rsa -b 4096 -N "" -f ~/.ssh/workshop -C workshop-dashboard >/dev/null
ID=$(oci compute instance launch -c $T --availability-domain "$AD" --shape VM.Standard.E2.1.Micro --image-id $IMG \
  --subnet-id $SN --assign-public-ip true --display-name workshop-dashboard \
  --user-data-file ~/ud.sh --ssh-authorized-keys-file ~/.ssh/workshop.pub \
  --wait-for-state RUNNING --max-wait-seconds 900 --query data.id --raw-output)
IP=$(oci compute instance list-vnics --instance-id $ID --query 'data[0]."public-ip"' --raw-output)
echo "INSTANCE $ID"
echo "PUBLIC_IP $IP"
echo "URL https://${IP//./-}.sslip.io"
