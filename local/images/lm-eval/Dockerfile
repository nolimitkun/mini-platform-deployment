FROM python:3.12-slim
RUN pip install --no-cache-dir "lm_eval[api,ifeval,math]==0.4.13"
# ifeval downloads nltk's punkt_tab at run time; the eval pods have no internet
RUN python -m nltk.downloader -d /usr/local/share/nltk_data punkt_tab
