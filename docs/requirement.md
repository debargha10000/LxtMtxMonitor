Currently sales files moves through multiple sytems before reaching their final destination

### LXT Flow

- Sales generared from a system
- Sents the data in a zip format to a SFTP Location
- another application picks up the file and sends it to a path in a server (network shared)
- here the zip is extracted to xml and then renamed to LXT and then sent to a date wise folder (all by the lxtxtrct 2 3 bat files)

### MTX flow

- MTX file genarated in SFTP location
- another application picks up the file and sends it to a server (not managed by us)

### Issues in SFTP
- LXT/MTX can get stuck in the SFTP location
- there might be some other files in the SFTP location other than zip which might hamper the actual zip file generation or subsequent transfer to another server
- LTX/MTX might not be generated at all for a long time which might lead to an issue with the source system itself

### Issues in Network path
- zip files itself are not arriving for a long time
- zip files arrive but are not being processed by the either or all of the 3 batch files
- the lxt file is generated and sent to the date wise folder but getting processes to the read folder



## What this script needs to do

- check for all of these issues and generate alerts for them
- should be configurable to send alerts to different addresses depending on the issue
- give out a report of a monitor of these files transfer

## What will be provided

- the SFTP host, username, password, location
- the network share host, username, password, location
- LXT file naming format thoroughout the flow (SFTP -> network share (3phases)-> datewise -> read)
- MTX file naming format thoroughout the flow (SFTP)
- file formats of the file, and only these should be allowed, others would generate an alert
- the SMTP details, server host, username, password, sender, receiver
- time durations for each place

## Test environment
some test environment is created for this project almost mirroring the production setup
- SFTP
- Network share
- SMTP

and the test py files are also created for them