# Yieldable BSC Transaction Monitor

This script monitors BSC blockchain transactions for USDT transfers involving the Yieldable contract and related wallets. It sends notifications to Discord when new transactions are detected.

## Features

- Monitors USDT transactions for specified BSC contracts
- Sends Discord notifications for deposits and distributions
- Tracks contract balances
- Provides Discord commands for checking balances and testing
- Comprehensive logging system

## Setup

1. Install the required dependencies:

```bash
pip install -r requirements.txt
```

2. Configure the `.env` file with your Discord credentials:

```
# Discord Bot Configuration
DISCORD_TOKEN=your_discord_bot_token
GUILD_ID=your_discord_server_id
CHANNEL_ID=your_discord_channel_id
```

3. Run the script:

```bash
python bsc_monitor.py
```

## Discord Commands

- `/check_balances` - Check the current USDT balances of all monitored contracts
- `/test_notification` - Test the notification system with a sample transaction

## Monitored Contracts

- Yieldable Contract: `0x0d252f554cC011D89416414b815d7707bB23cF14`
- Operations: `0x903dF903CD3fafFC32beAf78127ca5193DFCadce`
- Developer: `0xbacCDa0DD59D5121ed13c85c802dD03D12382a6E`
- Marketing: `0xDd0dE6583E49e2a9890a0da010Ec1036965f71f5`
- Investments: `0xC43fA4F44E58C3e01e6148242eBdFDff920B02cC`
- Treasury: `0x0Baf38dC7FcA07A58c64F657ffCcB471da1DE0a4`
- Support Treasury: `0xE42F3A5c4e0b73a026e70e65A17DAf78F0e4E24c`
- VGC Wallet (V2): `0x1900cf423cD5a69340A6482979DdA0da29Ce9093`
- Data Wallet: `0xa722cDBEC2be4ce92B83f403e3924bEb344AFe5B`

## Logging

The script logs all activities to both the console and a file named `bsc_monitor.log`. Check this file for debugging information if you encounter any issues.
