"""The OCPP configuration keys of the charger."""


def default_configuration(options):
    """key: [value, readonly]"""
    return {
        "AuthorizeRemoteTxRequests": ["true", False],
        "ChargeProfileMaxStackLevel": ["99", True],
        "ChargingScheduleAllowedChargingRateUnit": ["Current,Power", True],
        "ChargingScheduleMaxPeriods": ["24", True],
        # Security extension (whitepaper 2.3) and ISO 15118 Plug & Charge
        "AdditionalRootCertificateCheck": ["false", True],
        "CertificateSignedMaxChainSize": ["10000", True],
        "CertificateStoreMaxLength": ["20", True],
        "CpoName": [options.cpo_name, False],
        "ISO15118PnCEnabled": ["true", False],
        "SecurityProfile": [str(options.profile), False],
        "ClockAlignedDataInterval": ["0", False],
        "ConnectionTimeOut": ["60", False],
        "ConnectorPhaseRotation": ["0.RST,1.RST,2.RTS", False],
        "GetConfigurationMaxKeys": ["50", True],
        "HeartbeatInterval": ["30", False],
        "LocalAuthListEnabled": ["true", False],
        "LocalAuthListMaxLength": ["50", True],
        "LocalAuthorizeOffline": ["true", False],
        "LocalPreAuthorize": ["false", False],
        "MaxChargingProfilesInstalled": ["100", True],
        "MeterValueSampleInterval": [str(options.meter_interval), False],
        "MeterValuesAlignedData": ["", False],
        "MeterValuesSampledData": [
            "Current.Import,Energy.Active.Import.Register,Frequency,"
            "Power.Active.Import,SoC,Temperature,Voltage",
            False,
        ],
        "NumberOfConnectors": [str(options.connectors), True],
        "ResetRetries": ["2", False],
        "SendLocalListMaxLength": ["50", True],
        "StopTransactionOnEVSideDisconnect": ["true", False],
        "StopTransactionOnInvalidId": ["true", False],
        "StopTxnAlignedData": ["", False],
        "StopTxnSampledData": ["", False],
        "SupportedFeatureProfiles": [
            "Core,FirmwareManagement,LocalAuthListManagement,Reservation,"
            "SmartCharging,RemoteTrigger",
            True,
        ],
        "TransactionMessageAttempts": ["3", False],
        "TransactionMessageRetryInterval": ["60", False],
        "UnlockConnectorOnEVSideDisconnect": ["true", False],
    }
