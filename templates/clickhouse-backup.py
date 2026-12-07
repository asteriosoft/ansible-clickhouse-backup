#!/usr/bin/python3

import sys
import os
import shutil
import logging
import subprocess
import time
import requests
import argparse
import collections

remoteStorage = "{{ clickhouse_backup_remote_storage }}"
bucketDir = "{{ clickhouse_backup_bucket_path }}"
telergamApiToken = "{{ clickhouse_backup_telegram_bot_token }}"
telegramChatId = "{{ clickhouse_backup_telegram_chat_id }}"

def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("-t", "--tables",
                        help="required argument to define tables to backup",
                        required=True,
                        type=str)
    parser.add_argument("-p", "--period",
                        help="required argument to specify period type",
                        required=True,
                        choices=['full', 'diff'],
                        type=str)
    parser.add_argument("--remote-path",
                        help="optional argument to overwrite remote path from config or specify it explicity",
                        type=str, 
                        default=f"{bucketDir}")
    parser.add_argument('--enable-split-by-db',
                        help="optional flag to split backups for each db",
                        action="store_true")
    parser.add_argument('--remote-only',
                        help="optional argument to use only remote storage",
                        action="store_true")
    parser.add_argument("-v", "--verbose", 
                        help="increase output verbosity",
                        action="store_true")
    args = parser.parse_args()
    return args

def send_to_telegram(api_token,chat_id,message):
    if ( api_token and chat_id ):
        api_url = f"https://api.telegram.org/bot{api_token}/sendMessage"
        logging.debug(f"Sending telegram notification to chat'{chat_id}' with message '{message}' via url '{api_url}'")
        try:
            requests.post(api_url, json={"chat_id": chat_id, "text": message})
        except Exception as error:
            logging.error(f"Failed send message to telegram with error: {error}")

def check_clickhouse_backup():
    logging.debug("Check clickhouse-backup tool")
    cmd = subprocess.run(["clickhouse-backup", "--version"], stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    if cmd.returncode != 0:
        logging.error(f"clickhouse-backup tool is not available. Please check the clickhouse-backup tool before run the script.")
        sys.exit(1)
    logging.debug("clickhouse-backup tool is installed")

def split_tables(tables):
    combined_list = tables.split(",")
    groupped_dict = collections.defaultdict(list)
    for item in combined_list:
        groupped_dict[item.split('.')[0]].append(item.split('.')[1])
    logging.debug(f"Generated map for split backup: {sorted(groupped_dict.items())}")
    return groupped_dict

def create_clickhouse_backup(tables,backup_name):
    cmd = f"clickhouse-backup create --tables {tables} {backup_name}"
    logging.debug(f"Running command: {cmd}")
    process = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, universal_newlines=True)
    if process.returncode == 0:
        logging.info(f"Successfully created backup '{backup_name}'")
    else:
        logging.error(f"Backup '{backup_name}' creation failed with error: '{format(str(process.stdout.strip()))}'")
        cmd = f"clickhouse-backup clean && clickhouse-backup delete local {backup_name}"
        logging.debug(f"Running command: {cmd}")
        process = subprocess.run(cmd, shell=True)
        send_to_telegram(telergamApiToken, telegramChatId, "clickhouse-backup: backup creation failed")
        sys.exit(1)

def create_remote_clickhouse_backup(tables,backup_name,bucket_dir,backup_period):
    cmd = f'clickhouse-backup create_remote --delete-source --tables {tables} {"--diff-from-remote "+get_previous_backup_name(bucket_dir) if backup_period == "diff" else ""} {backup_name}'
    logging.debug(f"Running command: {cmd}")
    process = subprocess.run(cmd, shell=True, env={f'{remoteStorage.upper()}_PATH': f'{bucket_dir}'}, stdout=subprocess.PIPE, universal_newlines=True)
    if process.returncode == 0:
        logging.info(f"Successfully create and upload backup '{backup_name}' to the bucket path '{bucket_dir}'")
        if backup_period == "full":
            logging.debug(f"Removing 'diff' period backups from remote path '{bucket_dir}'")
            remove_remote_diff_backups(bucket_dir)
    else:
        logging.error(f"Backup '{backup_name}' creation failed with error: '{format(str(process.stdout.strip()))}'")
        cmd = f"clickhouse-backup clean && clickhouse-backup clean_remote_broken"
        logging.debug(f"Running command: {cmd}")
        process = subprocess.run(cmd, shell=True, env={f'{remoteStorage.upper()}_PATH': f'{bucket_dir}'})
        send_to_telegram(telergamApiToken, telegramChatId, "clickhouse-backup: backup creation failed")
        sys.exit(1)

def upload_clickhouse_backup(bucket_dir,backup_name,backup_period):
    cmd = f'clickhouse-backup upload {"--diff-from-remote "+get_previous_backup_name(bucket_dir) if backup_period == "diff" else ""} {backup_name}'
    logging.debug(f"Running command: {cmd}")
    process = subprocess.run(cmd, shell=True, env={f'{remoteStorage.upper()}_PATH': f'{bucket_dir}'})
    if process.returncode == 0:
        logging.info(f"Successfully upload backup '{backup_name}' to the bucket path '{bucket_dir}'")
        if backup_period == "full":
            logging.debug(f"Removing 'diff' period backups from remote path '{bucket_dir}'")
            remove_remote_diff_backups(bucket_dir)
    else:
        cmd = f"clickhouse-backup clean && clickhouse-backup clean_remote_broken"
        logging.debug(f"Running command: {cmd}")
        process = subprocess.run(cmd, shell=True, env={f'{remoteStorage.upper()}_PATH': f'{bucket_dir}'})
        send_to_telegram(telergamApiToken, telegramChatId, f"clickhouse-backup: failed upload '{backup_name}' to '{bucket_dir}'")
        sys.exit(1)

def get_previous_backup_name(bucket_dir):
    cmd = f"clickhouse-backup list remote last"
    logging.debug(f"Running command: {cmd}")
    process = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, universal_newlines=True, env={f'{remoteStorage.upper()}_PATH': f'{bucket_dir}'})
    if process.returncode != 0:
        logging.error(f"Failed to get previous backup name from the bucket path '{bucket_dir}' with error: '{format(str(process.stdout.strip()))}'")
        send_to_telegram(telergamApiToken, telegramChatId, f"clickhouse-backup: failed to get previous backup name from path '{bucket_dir}' during creating diff backup")
        sys.exit(1)
    # 'list remote last' prints the whole row in newer versions
    # ("<name>   <date> <time>   remote   <sizes>   <compression>"), the name only in older ones
    fields = process.stdout.split()
    if not fields:
        logging.error(f"No remote backup to diff from in the bucket path '{bucket_dir}'")
        send_to_telegram(telergamApiToken, telegramChatId, f"clickhouse-backup: no remote backup to diff from in path '{bucket_dir}' during creating diff backup")
        sys.exit(1)
    else:
        previous_backup_name = fields[0]
        logging.info(f"Successfully get previous backup name '{previous_backup_name}' from the bucket path '{bucket_dir}'")
    return previous_backup_name

def remove_local_backups(local_backup_white_list):
    logging.debug(f"Local backup white list to exclude from remove operation: {local_backup_white_list}")
    cmd = f"clickhouse-backup list local"
    logging.debug(f"Running command: {cmd}")
    process = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, universal_newlines=True)
    if process.returncode != 0:
        logging.error(f"Failed to get local backup list with error: '{format(str(process.stdout.strip()))}'")
        send_to_telegram(telergamApiToken, telegramChatId, f"clickhouse-backup: failed to get local backup list during cleaning local backups")
        sys.exit(1)
    else:
        local_backup_list_to_remove = []
        for item in process.stdout.splitlines():
            if item.split(None,1)[0] not in local_backup_white_list:
                local_backup_list_to_remove.append(item.split(None,1)[0])
        if not local_backup_list_to_remove:
            logging.info(f"There are no any local backups to remove")
        else:
            logging.info(f"Successfully get list of local backups to remove: '{local_backup_list_to_remove}'")
            for local_backup_to_remove in local_backup_list_to_remove:
                cmd = f"clickhouse-backup delete local {local_backup_to_remove}"
                logging.debug(f"Running command: {cmd}")
                process = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, universal_newlines=True)
                if process.returncode != 0:
                    logging.error(f"Failed to remove local backup '{local_backup_to_remove}' with error: '{format(str(process.stdout.strip()))}'")
                    send_to_telegram(telergamApiToken, telegramChatId, f"clickhouse-backup: failed to remove local backup '{local_backup_to_remove}' during cleaning local backups")
                    sys.exit(1)
                else:
                    logging.info(f"Successfully remove local backup '{local_backup_to_remove}'")
            logging.info(f"Successfully removed all local backups")

def remove_remote_diff_backups(bucket_dir):
    cmd = f"clickhouse-backup list remote"
    logging.debug(f"Running command: {cmd}")
    process = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, universal_newlines=True, env={f'{remoteStorage.upper()}_PATH': f'{bucket_dir}'})
    if process.returncode != 0:
        logging.error(f"Failed to get backup list from the bucket path '{bucket_dir}' with error: '{format(str(process.stdout.strip()))}'")
        send_to_telegram(telergamApiToken, telegramChatId, f"clickhouse-backup: failed to get remote diff backup list from path '{bucket_dir}' during cleaning remote backups")
        sys.exit(1)
    else:
        logging.debug(f"Getting list of 'diff' backups to remove from '{bucket_dir}'")
        diff_backup_list_to_remove = []
        for item in process.stdout.splitlines():
            if "-diff" in item:
                diff_backup_list_to_remove.append(item.split(None,1)[0])
        if not diff_backup_list_to_remove:
            logging.info(f"There are no any 'diff' backups to remove in the bucket path '{bucket_dir}'")
        else:
            logging.info(f"Successfully get list of diff backups from the bucket path '{bucket_dir}': '{diff_backup_list_to_remove}'")
            for diff_backup_to_remove in diff_backup_list_to_remove:
                cmd = f"clickhouse-backup delete remote {diff_backup_to_remove}"
                logging.debug(f"Running command: {cmd}")
                process = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, universal_newlines=True, env={f'{remoteStorage.upper()}_PATH': f'{bucket_dir}'})
                if process.returncode != 0:
                    logging.error(f"Failed to remove remote backup '{diff_backup_to_remove}' from the bucket path '{bucket_dir}' with error: '{format(str(process.stdout.strip()))}'")
                    send_to_telegram(telergamApiToken, telegramChatId, f"clickhouse-backup: failed to remove remote backup '{diff_backup_to_remove}' from path '{bucket_dir}' during cleaning remote backups")
                    sys.exit(1)
                else:
                    logging.info(f"Successfully removed remote diff backup '{diff_backup_to_remove}' from the bucket path '{bucket_dir}'")
            logging.info(f"Successfully removed all remote diff backups from the bucket path '{bucket_dir}'")

def main():
    args = parse_args()
    logging.basicConfig(format="%(asctime)s:%(levelname)s:%(message)s", level=logging.DEBUG if args.verbose else logging.INFO)
    check_clickhouse_backup()
    local_backup_white_list = list()
    if args.enable_split_by_db:
        for db,tables in split_tables(args.tables).items():
            backup_list = list()
            for table in tables:
                backup_list.append(db+"."+table)
            backup_name = f"{db}-{time.strftime('%Y%m%d.%H%M')}-{args.period}"
            if args.period == "full":
                local_backup_white_list.append(backup_name)
            if args.remote_only:
                create_remote_clickhouse_backup(",".join(backup_list),backup_name,args.remote_path+"/"+db,args.period)
            else:
                create_clickhouse_backup(",".join(backup_list),backup_name)
                upload_clickhouse_backup(args.remote_path+"/"+db,backup_name,args.period)
    else:
        backup_name = f"{time.strftime('%Y%m%d.%H%M')}-{args.period}"
        if args.period == "full":
            local_backup_white_list.append(backup_name) 
        if args.remote_only:
            create_remote_clickhouse_backup(args.tables,backup_name,args.remote_path,args.period)
        else: 
            create_clickhouse_backup(args.tables,backup_name)
            upload_clickhouse_backup(args.remote_path,backup_name,args.period)
    if args.period == "full" and not args.remote_only:
        remove_local_backups(local_backup_white_list)

if __name__ == "__main__":
    main()