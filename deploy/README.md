# Setting up the live server

For whoever sets up HBE Ops on AWS with a Neon database. Allow about two hours, plus waiting time for
the web address. Menu names on the AWS, Neon and GitHub sites may differ slightly from those here.

**Never put the database address, passwords or keys in GitHub, email or chat.** Keep them in the
company's password manager.

## Before you start

- An AWS account and a Neon account in the company's name, both with two-step login.
- A web address you control, such as `ops.yourcompany.com`, and someone who can change its DNS.

## 1. Create the database (Neon)

1. Choose the **Launch** plan. The free plan runs out partway through the month, because the app checks
   classes every minute.
2. Create a project: **PostgreSQL 16**, region **AWS Asia Pacific (Singapore)**. The region can't be
   changed later.
3. In the compute settings, set the smallest size to 0.25 and the largest to 1. This limits the cost.
4. Set the restore history to 7 days.
5. Select **Connect** and copy the address that starts with `postgresql://` to the password manager.

## 2. Create the backup storage (AWS S3)

1. Create a bucket in Singapore (`ap-southeast-1`). Keep **Block all public access** on, and turn
   **Versioning** on.
2. Add a lifecycle rule that deletes files after the time your data policy allows, for example 90 days.
3. In IAM, create a user called `hbe-backup` with no console access and only this permission. Put your
   bucket's name in place of `BUCKET`. The user can't delete backups, even if the server is broken into.

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {"Effect": "Allow", "Action": ["s3:PutObject", "s3:GetObject"], "Resource": "arn:aws:s3:::BUCKET/*"}
     ]
   }
   ```

4. Create an access key for that user and save it in the password manager.

## 3. Create the server (AWS Lightsail)

1. Create an instance: region **Singapore**, **Linux**, **OS only**, **Ubuntu 24.04**, 2 GB memory.
2. Under **Networking**, attach a **static IP**.
3. In the firewall, allow **HTTP (80)** and **HTTPS (443)**. Limit **SSH (22)** to your office address
   and the Lightsail browser login.
4. In your DNS, add an **A record** for the web address, pointing to the static IP. Wait until
   `ping ops.yourcompany.com` shows that IP.

## 4. Install

Open the server's terminal from the Lightsail page. Run these one at a time.

```bash
sudo git clone https://github.com/evolvian2026/HBE-OPS.git /opt/hbe-ops
```

```bash
sudo /opt/hbe-ops/deploy/setup.sh
```

It asks for the web address, the Neon address, a help number for trainers and the bucket name. If it
stops with an error, fix what it says and run it again. The first backup fails until the next step.

Give it the backup user's key. Region: `ap-southeast-1`. Output format: leave empty.

```bash
sudo /opt/hbe-ops-aws/bin/aws configure
```

```bash
sudo hbe-backup
```

It must end with `Copied to s3://…`. Then create the first admin:

```bash
sudo hbe-manage create_admin
```

## 5. Check before using real data

- [ ] The web address opens with a padlock, and the admin can log in.
- [ ] The home page shows no server warning.
- [ ] Import the sample files, then check in to a class from a phone on campus.
- [ ] A class that nobody starts raises an alert 5 minutes after its start time.
- [ ] Restart the server from the Lightsail page. The app comes back by itself.
- [ ] Practise a restore (below).
- [ ] A free monitoring service watches `https://<web address>/health/` and calls or emails someone
      when it does not answer `ok`. This also catches a stopped class check.
- [ ] The GitHub repository is private (below).

Then start clean: create a second, empty database in Neon, run `sudo hbe-set DATABASE_URL` with its
address, run `sudo hbe-backup`, and create the admin again.

## Practise a restore

Do this before going live and every three months. It never changes the live database.

1. In Neon, create an empty database called `practice` and copy its address.
2. List the backups, then restore the newest. It asks for the address.

   ```bash
   sudo ls -lt /var/backups/hbe-ops
   ```

   ```bash
   sudo hbe-restore /var/backups/hbe-ops/<file>
   ```

3. Compare the counts with the live app, then delete `practice` in Neon.

**In a real emergency:** for a mistake in the last 7 days, use Neon's own restore first, as it loses the
least. If Neon itself is lost, create a new project, run `hbe-restore` with its address, then
`sudo hbe-set DATABASE_URL`. If the server is lost, repeat steps 3 and 4 with the same Neon address.
At most a day's data is lost when restoring from a nightly backup.

## Make the repository private

Do this before real data goes in. On GitHub's free plan it also turns off the preview site.

1. On GitHub: **Settings > General > Change visibility**.
2. On the server, make a read-only key and show it:

   ```bash
   sudo ssh-keygen -t ed25519 -N "" -f /root/.ssh/id_ed25519
   ```

   ```bash
   sudo cat /root/.ssh/id_ed25519.pub
   ```

3. On GitHub, add it under **Settings > Deploy keys**, without write access.
4. Point the server to it:

   ```bash
   sudo git -C /opt/hbe-ops remote set-url origin git@github.com:evolvian2026/HBE-OPS.git
   ```

   ```bash
   sudo git -C /opt/hbe-ops fetch
   ```

   Compare the fingerprint it shows with
   [GitHub's published ones](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints)
   before you answer yes.

## Everyday commands

| To | Run |
|---|---|
| Install a new version (best outside class hours) | `sudo hbe-update` |
| Change a setting, such as `WHATSAPP_TOKEN` | `sudo hbe-set WHATSAPP_TOKEN` |
| Back up now | `sudo hbe-backup` |
| See errors from the app | `sudo journalctl -u hbe-ops -n 50` |
| See errors from the class check | `sudo journalctl -u hbe-check -n 50` |
| See errors from the backup | `sudo journalctl -u hbe-backup -n 50` |

`hbe-update` backs up first, and changes nothing if the new version can't start. Security updates install
by themselves, but restart the server from the Lightsail page once a month, outside class hours.
