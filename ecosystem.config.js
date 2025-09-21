module.exports = {
  apps: [{
    name: 'yieldable-monitor',
    script: 'yieldable_monitor.py',
    interpreter: 'python3',
    autorestart: true,
    watch: false,
    max_memory_restart: '1G',
    env: {
      NODE_ENV: 'production'
    },
    error_file: 'logs/err.log',
    out_file: 'logs/out.log',
    log_date_format: 'YYYY-MM-DD HH:mm:ss',
    merge_logs: true,
    // Log rotation settings
    max_size: '10M',          // rotate when file reaches 10MB
    retain: '10',             // keep up to 10 rotated files
    compress: true            // compress rotated logs
  }]
};
