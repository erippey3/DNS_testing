# Table of contents 

* [Overview](#overview)
* [Files](#files)
* [Quickstart Guide](#quickstart-guide)
* [Mobile Simulation](#mobile-simulation)

# Overview

This repository is meant provide the tools to replicate the study in the academic paper, [Comparing the Effects of DNS, DoT, and DoH on Web Performance](https://dl.acm.org/doi/abs/10.1145/3366423.3380139). The tools enable the measurement of DNS response time and page load times using 
Cloudflare and Google DNS resolvers using unencrypted DNS over port 53 (do53), DNS over TCP (DoT), and DNS over HTTPS (DoH).

# Files 

## dns_to_csv.py

Converts data from sql database to csv file with controllable levels of granularity. Note you cannot run --page and dns at the same time. 

**usage:**

produce dns load or page time data with no aggregation

```bash
python3 dns_to_csv.py --db <path-to-db> --csv <output-csv-path> <--page or --dns> --aggregation-level 0
```

produce dns load or page time data aggregating all iterations of the same configuration parameters. i.e. linkedin.com for do53, home network, default shape, on cloudflare produces one row aggregated from 30 iterations

```bash
python3 dns_to_csv.py --db <path-to-db> --csv <output-csv-path> <--page or --dns> --aggregation-level 1
```

produce dns load or page time data aggregating all domains under the same configuration parameters for a dns resolver. i.e. all domains under cloudflare for DoH, home network, default shape

Recommended for readability

```bash
python3 dns_to_csv.py --db <path-to-db> --csv <output-csv-path> <--page or --dns> --aggregation-level 2
```

## dns_web_benchmark.py

Engine of the dns experiments. This is the file that contains the dnspython and selenium bindings, and what makes the dns stub for page load times. 

You do not need to directly interact with this file, but feel free to look through it.

## experiment.py

This is the orchestrator of the experiment, this is the file that decides what to run, where to save it, and interacts with *dns_web_benchmark.py*. This is the file you will call to run the experiment. 

**usage:**

```bash
python3 experiment.py --db <path-to-database> --config <path-to-config-file>
```

Database file does not need to exist before first iteration, config file must be consistent for every invocation of experiment.py for a particular database. 

Once the train starts, it doesn't stop, so make sure you like your configuration.

## config.json

File that determines, what protocols are tested, what shape is tested, if dnssec is tested, what resolvers are tested, and more. 

**vantage**: The location from which we are testing. For logging / data collection purposes only. i.e. falcon, rlogin, 5G

**domains_file**: The path to the domains file. Use absolute path and not relative path.

**cycles**: Number of iterations each test parameter is run. For example, 10 cycles for do53, dot, doh, dnssec enable, dnssec disable, cloudflare, and google means 70 tests. So prepare for ~70 hours of tests. "modes" are run at the same time, they don't count towards different test times.

**repeats**: Number of times a domain is tested per cycle. Recomended to set this to 1. No reason to do otherwise.

**protocols**: Protocols that are in the testing pool. Acceptable values are "do53", "dot", and "doh".

**shapes**: This is the shape of the network. This if for logging and data / collection purposes only. i.e. default, 5G, 4G

**dnssec**: determines if dnssec is included in testing. This requires at least 1 value. Acceptable values are true and false.

**modes**: determines which of "page load time" and "dns latency" test types are included in testing parameters. This requires at least 1 value. Acceptable values are "dns" and "page".

**modes**: Types of DNS queries made. For our purposes "A" should suffice.

**dns_resolvers**: determines which dns servers are used as resolvers. This requires at least 1 value. Implemented values are "cloudflare" and "google". Any further resolvers require modification to dns_web_benchmark.py.

**timeout**: Time spent waiting for timeout in page load time test.

**seed**: used for all random operations such as shuffling.

**dns_stub_port**: port used for python DNS stub as part of page load time testing. Recommended to use port above 1024 as any ports below usually require root access.

**cooldown_seconds**: Time in seconds after completion of one test iteration until the next may start. Given each test takes ~55 minutes and the cron job configuration below on the hour, its recommended to leave this at 0.

**prepare_command**: A list of shell scripts to run before each test. Added in theory for network shaping commands.

**cleanup_command**: A list of shell commands to run after each test. Added in theory to clean up network shaping commands. 


## test-domains.txt

This is the set of 1000 domains that was used for all prior testing.


# Quickstart Guide

Create a python environment and install dependencies

```bash
python3 -m venv .venv
.venv/bin/pip install 'dnspython[doh]' selenium
```

If you want to run a single test iteration manually

```bash
cd <project_root_directory>
./venv/bin/python3 experiment.py --config config.json --db <path_to_db (i.e. mobile_5G_db)>
```

If you want to run tests as a cron job, having test run automatically at the top of the hour

Open up the cron jobs task list and add an entry
```bash
crontab -e
```

This will open up an editing window in either vim or nano

enter a new job such as the following
```
0 * * * * <absolute/path/to/.venv/bin/python3> -u experiment.py --config <absolute/path/to/config.json> --db <absolute/path/to/database>>
```


# Mobile Simulation

In order to simulate the shape of a mobile connection using 4G or 5G networks, 
there are scripts included that shape the network. 

These scripts require root permission in order to run. However, it's not advisable 
to run the experiment itself as root. One way to accomplis this is to make the 
setup and teardown files system executables and giving root permission to execute
specifically those files. To accomplish this, run the following as root or with 
sudo:

```bash
mkdir -p /usr/local/sbin/dns-experiment

install -o root -g root -m 755 setup_4G_lossy.sh setup_4G.sh setup_5G_lossy.sh setup_5G.sh cleanup_wrapper.sh /usr/local/sbin/dns-experiment

visudo -f /etc/sudoers.d/snd-experiment
```

with /etc/sudoers.d/dns-experiment open, enter the following

```
<username> ALL=(root) NOPASSWD: /usr/local/sbin/dns-experiment/setup_4G.sh ""
<username> ALL=(root) NOPASSWD: /usr/local/sbin/dns-experiment/setup_4G_lossy.sh ""
<username> ALL=(root) NOPASSWD: /usr/local/sbin/dns-experiment/setup_5G.sh ""
<username> ALL=(root) NOPASSWD: /usr/local/sbin/dns-experiment/setup_5G_lossy.sh ""
<username> ALL=(root) NOPASSWD: /usr/local/sbin/dns-experiment/cleanup_network_shape.sh ""
```

Finally validate the configuration with 

```bash
visudo -c
```

uncomment the specific network shape desired in setup_wrapper.sh, add the absolute
path to setup_wrapper.sh in prepare_command in config.json, and add the absolute 
path to cleanup_wrapper.sh in cleanup_command in config.json.


