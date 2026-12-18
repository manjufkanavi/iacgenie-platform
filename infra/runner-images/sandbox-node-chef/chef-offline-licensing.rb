# SPDX-License-Identifier: MPL-2.0
# Chef 19 offline licensing bypass for IaCGenie SANDBOX nodes ONLY.
#
# Chef Infra 19 contacts https://services.chef.io/licensing on every run with
# no offline escape, which makes air-gapped convergence impossible. These stubs
# return synthetic license values so a sandbox converge never touches the
# network. This file is baked into iacgenie-sandbox-node-chef and loaded via
# RUBYOPT; it applies ONLY to throwaway sandbox containers (SIMULATED watermark)
# and must NEVER be used against real Chef products or production infrastructure.
require "chef"
require "chef/licensing"

# Force the GLOBAL licensing context and make Local.detected? tolerate an
# offline environment (it otherwise raises RestfulClientConnectionError).
module ChefLicensing
  ChefLicensing::LicensingService::Local.singleton_class.class_eval do
    def detected?
      false
    end
  end
  ChefLicensing::Config.is_local_license_service = false
end

# Synthetic license fetch + entitlement pass (no network).
class Chef::Licensing
  class << self
    def fetch_and_persist(*_args)
      ["iacgenie-sandbox-offline-license"]
    end

    def check_software_entitlement!(*_args)
      true
    end
  end
end