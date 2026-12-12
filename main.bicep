targetScope = 'resourceGroup'

@description('Globally unique name for the Foundry resource. Use lowercase letters, numbers, and hyphens only.')
@minLength(2)
@maxLength(64)
param foundryName string

@description('The one IPv4 public egress IP permitted to call the Foundry endpoint, for example 203.0.113.10.')
param allowedPublicIp string

@description('Azure region with available capacity for all requested Global Standard deployments.')
param location string = resourceGroup().location

@description('Tokens per minute (in thousands) allocated to each Global Standard model deployment. Capacity availability is region/subscription dependent.')
@minValue(1)
param modelCapacity int = 10

@description('A short label used in resource tags.')
param environment string = 'dev'

var deploymentNames = {
  luna: 'luna'
  astra: 'astra'
  sol: 'sol'
  terra: 'terra'
}

var allowedPublicIpCidr = '${allowedPublicIp}/32'

var commonTags = {
  environment: environment
  managedBy: 'bicep'
  workload: 'litellm-foundry'
}

// The account firewall below, not the NSG, is what restricts calls to a
// Microsoft Foundry public PaaS endpoint. NSGs apply only to VNet resources.
resource foundry 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: foundryName
  location: location
  kind: 'AIServices'
  sku: {
    name: 'S0'
  }
  tags: commonTags
  properties: {
    customSubDomainName: foundryName
    publicNetworkAccess: 'Enabled'
    networkAcls: {
      defaultAction: 'Deny'
      bypass: 'None'
      ipRules: [
        {
          value: allowedPublicIp
        }
      ]
    }
    // Local authentication remains enabled solely because this deployment
    // intentionally retrieves an API key. Prefer Entra ID in production.
    disableLocalAuth: false
    restrictOutboundNetworkAccess: true
  }
}

resource luna 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: foundry
  name: deploymentNames.luna
  sku: {
    name: 'GlobalStandard'
    capacity: modelCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: 'gpt-6-luna'
      version: '2026-09-22'
    }
    raiPolicyName: 'Microsoft.DefaultV2'
  }
}

resource astra 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: foundry
  name: deploymentNames.astra
  dependsOn: [
    luna
  ]
  sku: {
    name: 'GlobalStandard'
    capacity: modelCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: 'gpt-6.2-astra'
      version: '2026-11-17'
    }
    raiPolicyName: 'Microsoft.DefaultV2'
  }
}

resource sol 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: foundry
  name: deploymentNames.sol
  dependsOn: [
    astra
  ]
  sku: {
    name: 'GlobalStandard'
    capacity: modelCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: 'gpt-6.2-sol'
      version: '2026-11-17'
    }
    raiPolicyName: 'Microsoft.DefaultV2'
  }
}

resource terra 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: foundry
  name: deploymentNames.terra
  dependsOn: [
    sol
  ]
  sku: {
    name: 'GlobalStandard'
    capacity: modelCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: 'gpt-6.1-terra'
      version: '2026-10-26'
    }
    raiPolicyName: 'Microsoft.DefaultV2'
  }
}

// This subnet/NSG is deliberately isolated from Foundry. It is ready for a
// future private client or VPN design, but it does not secure the PaaS public
// endpoint. The Foundry account firewall above does that today.
resource clientNsg 'Microsoft.Network/networkSecurityGroups@2025-01-01' = {
  name: '${foundryName}-client-nsg'
  location: location
  tags: union(commonTags, {
    purpose: 'future-private-client-subnet; not a Foundry public-endpoint firewall'
  })
  properties: {
    securityRules: [
      {
        name: 'AllowHttpsFromOperatorIp'
        properties: {
          description: 'Allows HTTPS from the operator public IP to future private client workloads only.'
          protocol: 'Tcp'
          sourcePortRange: '*'
          destinationPortRange: '443'
          sourceAddressPrefix: allowedPublicIpCidr
          destinationAddressPrefix: '*'
          access: 'Allow'
          priority: 100
          direction: 'Inbound'
        }
      }
      {
        name: 'DenyAllInbound'
        properties: {
          description: 'Explicitly deny every other inbound connection.'
          protocol: '*'
          sourcePortRange: '*'
          destinationPortRange: '*'
          sourceAddressPrefix: '*'
          destinationAddressPrefix: '*'
          access: 'Deny'
          priority: 4096
          direction: 'Inbound'
        }
      }
    ]
  }
}

resource clientVnet 'Microsoft.Network/virtualNetworks@2025-01-01' = {
  name: '${foundryName}-vnet'
  location: location
  tags: commonTags
  properties: {
    addressSpace: {
      addressPrefixes: [
        '10.42.0.0/16'
      ]
    }
    subnets: [
      {
        name: 'private-client'
        properties: {
          addressPrefix: '10.42.1.0/24'
          networkSecurityGroup: {
            id: clientNsg.id
          }
        }
      }
    ]
  }
}

output foundryResourceName string = foundry.name
output openAiV1BaseUrl string = 'https://${foundry.name}.openai.azure.com/openai/v1'
output allowedPublicIp string = allowedPublicIp
output deploymentNames object = deploymentNames
output nsgResourceId string = clientNsg.id
